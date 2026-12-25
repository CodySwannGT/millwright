"""Private operator registry. No authority or provider credentials in project checkouts."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

SCRIPTS = Path(__file__).resolve().parent
VERSION = json.loads((SCRIPTS.parent / "docs/changelog.json").read_bytes())["history"][0]["version"]
SIGNER = "f4aa0dfd14353a49a1831544a3f85eebcdca522e64c6d63b9ad6f56cc54bd64d"
NAME = r"[a-z][a-z0-9-]{0,30}[a-z0-9]"
ID = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
REGION = r"(?!cn-|us-gov-|us-iso)[a-z]{2}(-[a-z]+)+-[0-9]+"
# Match native identities and public recipients. The age CLI validates the encoding and checksum.
_AGE_DIGIT = "[023456789acdefghjklmnpqrstuvwxyz]"
AGE_IDENTITY = r"AGE-SECRET-KEY-(?:PQ-)?1" + _AGE_DIGIT.upper() + "+"
AGE_CLASSIC = "age1" + _AGE_DIGIT + "{58}"
AGE_RECIPIENT = "(?:" + AGE_CLASSIC + "|age1pq1" + _AGE_DIGIT + "{1952})"
COMMON = dict(slots=1, agents=[], projects=[], routes=[])
AWS = dict(profile="", instanceType="m7i.xlarge", storageGiB=200, backupRecipient="", sshKey="", tailscaleParameter="", rex=False)
SSH = dict(home="/srv/millwright/home", prefix="/srv/millwright/platform", feed="/srv/millwright/feed")


class Invalid(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Invalid(reason)


def encode(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def issue_choices(project, selected, approval):
    """An approval can replay either reviewed answer without a second prompt or saved workstation state."""
    if selected is not None:
        require(selected in ("factory", "shared"), "invalid_issue_ownership")
        return (selected,)
    if approval is not None:
        return ("factory", "shared")
    if sys.stdin.isatty() and sys.stderr.isatty():
        print(f"Should the factory own issue triage for {project}?\n"
              "Yes includes all GitHub issues. No shares triage using a label (default: millwright).\n"
              "This only sets a preference for a future connection. [Y/n] ", end="", file=sys.stderr, flush=True)
        answer = sys.stdin.readline()
        require(answer and answer.strip().lower() in ("", "yes", "y", "no", "n"), "answer_yes_or_no")
        if answer.strip().lower() in ("no", "n"):
            return ("shared",)
    return ("factory",)


def unique(pairs):
    require(len(dict(pairs)) == len(pairs), "duplicate_field")
    return dict(pairs)


def read(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024, "missing_" + path.stem
            if path.name in ("plan.json", "status.json", "inspection.json", "factory.json") else "invalid_file")
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data if isinstance(data, bytes) else encode(data))
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def directory():
    path = Path(os.environ.get("MW_OPERATOR_HOME", Path.home() / ".millwright-operator"))
    require(path.is_absolute(), "absolute_operator_home_required")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(path)
    return path


def private(path):
    s = path.lstat()
    require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and not s.st_mode & 0o077,
            "private_operator_directory_required")


def lock(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def run(cmd, error, timeout=120, **kw):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, **kw)
    except (OSError, subprocess.TimeoutExpired):
        raise Invalid(error) from None
    require(not p.returncode, error)
    return p.stdout


def valid(pattern, v):
    return isinstance(v, str) and re.fullmatch(pattern, v) and ".." not in v


def burstable(instance_type):
    """T3 and T3a, the burstable x86 Nitro families the host template supports."""
    return bool(re.fullmatch(r"t3a?\.[a-z0-9]+", instance_type))


def example(provider):
    if provider == "ssh":
        return dict(provider="ssh", host="acme-factory", hostname="acme", **SSH,
                    trust="/absolute/path/to/trust.pem", **COMMON)
    return dict(provider="aws", account="123456789012", region="us-east-1", vpc="vpc-0123456789abcdef0",
                subnet="subnet-0123456789abcdef0", az="us-east-1a", ami="ami-0123456789abcdef0",
                bucket="acme-private-installers", publicIpv4=False, cpuCredits="standard", **AWS, **COMMON)


def validate(config):
    require(isinstance(config, dict) and config.get("provider") in ("aws", "ssh"), "invalid_provider")
    aws = config["provider"] == "aws"
    c = {**COMMON, **(AWS if aws else SSH), **config}
    fields = example(c["provider"])
    for optional in ("publicIpv4", "cpuCredits"):
        if aws and optional not in c:
            fields.pop(optional)  # Preserve previous registration hashes.
    require(c.keys() == fields.keys(), "unexpected_or_missing_config_fields")
    require(type(c.get("publicIpv4", False)) is bool, "invalid_public_ipv4")
    # Unlimited lets a burstable host use more than its baseline and bills the surplus. Only T3 and T3a burst here.
    require(c.get("cpuCredits", "standard") in ("standard", "unlimited"), "invalid_cpu_credits")
    require(c.get("cpuCredits", "standard") == "standard" or burstable(c.get("instanceType", "")),
            "cpu_credits_need_burstable_instance")
    require(type(c["slots"]) is int and 1 <= c["slots"] <= 128, "invalid_slots")
    for group in ("agents", "projects", "routes"):
        items = c[group]
        require(isinstance(items, list) and len(items) <= 32 and all(valid(ID, i) for i in items)
                and len(set(items)) == len(items), "invalid_" + group)
    require(set(c["agents"]) <= {"claude", "codex"}, "invalid_agents")
    if not aws:
        require(valid(ID, c["host"]) and valid(ID, c["hostname"]), "invalid_host")
        for k in ("feed", "prefix", "home", "trust"):
            require(valid(r"/[A-Za-z0-9_/.-]+", c[k]) and str(Path(c[k])) == c[k], "invalid_" + k)
        return c
    patterns = dict(account=r"[0-9]{12}", region=REGION, profile=r"[a-zA-Z0-9_.-]{0,100}",
                    instanceType=r"[a-z][a-z0-9-]*\.[a-z0-9]+", bucket=r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]",
                    # The stock Ubuntu bootstrap installs a version without hybrid recipients.
                    backupRecipient="(?:" + AGE_CLASSIC + ")?",
                    sshKey=r"(ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43})?",
                    tailscaleParameter=r"(?:/[A-Za-z0-9_.-]+)*")
    for k in ("vpc", "subnet", "ami"):
        patterns[k] = k + r"-(?:[a-f0-9]{8}|[a-f0-9]{17})"
    for k, pattern in patterns.items():
        require(valid(pattern, c[k]), "invalid_" + k)
    require(valid(re.escape(c["region"]) + "[a-z]", c["az"]), "invalid_az")
    require(type(c["storageGiB"]) is int and 20 <= c["storageGiB"] <= 16384, "invalid_storage")
    require(type(c["rex"]) is bool and (not c["rex"] or c["sshKey"]), "rex_requires_ssh_public_key")
    return c
