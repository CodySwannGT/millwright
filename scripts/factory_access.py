"""Manage optional private operator access without replacing the AWS stack or its original receipt."""

import base64
import gzip
import hashlib
from ipaddress import IPv4Address, IPv4Network
import re
import tempfile
import webbrowser

import factory_cloud as cloud
from factory_common import Invalid, SCRIPTS, encode, read, require, run, save, sha, valid

SCRIPT = SCRIPTS / "aws_access.sh"
KEY = r"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}"
# A phone's Secure Enclave can only create the second kind.
DEVICE = KEY + r"|ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBB[A-Za-z0-9+/]{86}="
EMAIL = r"[a-zA-Z0-9_+.-]{1,64}@[a-zA-Z0-9.-]{1,190}"
ERRORS = {"preflight", "identity", "ownership", "ssh", "logout", "rex", "firewall", "tailscale",
          "network_identity", "preferences"}


def settings(raw):
    require(isinstance(raw, dict) and set(raw) <= {"sshKey", "deviceKeys", "rex", "tailscaleLogin", "tailnet"},
            "invalid_access_config")
    c = dict({"rex": False, "tailscaleLogin": "", "tailnet": ""}, **raw)
    require(valid(KEY, c.get("sshKey")) and type(c["rex"]) is bool, "access_requires_ed25519_public_key")
    login, net = c["tailscaleLogin"], c["tailnet"]
    require((login == net == "") or (valid(EMAIL, login) and
            (valid(EMAIL, net) or valid(r"[a-zA-Z0-9.-]{1,253}", net))), "expected_tailscale_account_and_network")
    devices = c.pop("deviceKeys", {})
    require(isinstance(devices, dict) and len(devices) <= 5 and all(
        valid(r"[a-z][a-z0-9-]{0,30}", name) and valid(DEVICE, key) for name, key in devices.items()),
        "invalid_device_keys")
    require(len({c["sshKey"], *devices.values()}) == len(devices) + 1, "duplicate_device_key")
    return dict(c, deviceKeys=devices) if devices else c


def base(options):
    """Everything except device keys, which can change without withdrawing access."""
    return {k: v for k, v in options.items() if k != "deviceKeys"}


def fingerprint(key):
    """The form that ssh-keygen and SSH clients show, so an owner can compare it with the device."""
    digest = hashlib.sha256(base64.b64decode(key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def no_ingress(c, receipt):
    instance = cloud.aws(c, "ec2", "describe-instances", "--instance-ids", receipt["instance"])
    host = instance["Reservations"][0]["Instances"][0]
    require(host["InstanceId"] == receipt["instance"] and host["VpcId"] == c["vpc"] and
            host["SubnetId"] == c["subnet"] and host["PrivateIpAddress"] == receipt["private_ip"] and
            host["State"]["Name"] == "running", "host_changed")
    ids = {group["GroupId"] for eni in host["NetworkInterfaces"] for group in eni["Groups"]}
    require(ids, "no_security_groups")
    groups = cloud.aws(c, "ec2", "describe-security-groups", "--group-ids", *sorted(ids))["SecurityGroups"]
    require({g["GroupId"] for g in groups} == ids and all(not g["IpPermissions"] for g in groups),
            "factory_inbound_rules_detected")


def command(script, payload, mode):
    # Never execute a file from a worker-writable host path as root. The approval binds these bytes.
    encoded = base64.b64encode(gzip.compress(script, mtime=0)).decode()
    config = base64.b64encode(encode(payload)).decode()
    require(mode in ("apply", "disable", "status") and len(encoded) + len(config) < 14000, "invalid_access_command")
    return f"""set -eu
umask 077
d=$(mktemp -d /run/mw.XXXXXXXX)
trap 'rm -rf "$d"' EXIT
echo {config} | base64 -d >"$d/config"
echo {encoded} | base64 -d | gzip -d >"$d/access"
echo "{sha(script)}  $d/access" | sha256sum --check --status -
bash "$d/access" {mode} "$d/config"
"""


def observe(c, receipt, options, mode, script, recipient="", host_key=""):
    if mode != "disable":
        cloud.identity(c)
        no_ingress(c, receipt)
    payload = dict(options, name=receipt["name"], controller=receipt["controller"],
                   recipient=recipient, hostKey=host_key)
    reply = cloud.remote(c, receipt, command(script, payload, mode))
    if reply.get("error") in ERRORS:
        raise Invalid("access_" + reply["error"] + "_failed")
    if mode == "disable":
        require(reply == {"state": "disabled"}, "access_disable_unconfirmed")
        return reply
    require(reply["state"] in ("pending", "ready") and valid(KEY, reply["hostKey"]), "invalid_access_readback")
    if reply["state"] == "ready" and options["tailscaleLogin"]:
        require(IPv4Address(reply["ip"]) in IPv4Network("100.64.0.0/10"), "invalid_tailscale_address")
    else:
        require(reply["ip"] == "", "unexpected_tailscale_address")
    return reply


def browser(private, sealed):
    url = run(["age", "-d", "-i", private], "login_decryption_failed",
              input=base64.b64decode(sealed, validate=True)).decode().strip()
    require(re.fullmatch(r"https://login\.tailscale\.com/a/[a-zA-Z0-9_-]{8,150}", url),
            "unrecognized_login_url")
    require(webbrowser.open(url, new=2), "open_browser_failed")


def access(path, c, raw, approval, login=False):
    require(c["provider"] == "aws", "aws_only")
    receipt = read(path / "deployment.json")
    require(receipt["config"] == sha(encode(c)) and receipt["name"] == path.name and
            receipt.get("controller"), "run_factory_status")
    file = path / "access.json"
    previous = read(file) if file.exists() else None
    bootstrap = any(c[k] for k in ("sshKey", "rex", "tailscaleParameter"))
    require(not bootstrap, "access_managed_by_bootstrap")
    if raw is None:
        require(previous, "no_managed_access")
        options = settings(previous["options"])
        mode = "disable"
    else:
        options = settings(raw)
        require(not previous or base(previous["options"]) == base(options), "disable_existing_access_first")
        mode = "apply"
    require(not login or (approval and mode == "apply" and options["tailscaleLogin"]), "approved_login_required")
    script = SCRIPT.read_bytes()
    devices = {name: fingerprint(key) for name, key in options.get("deviceKeys", {}).items()}
    plan = dict(name=path.name, mode=mode, account=c["account"], region=c["region"], controller=receipt["controller"],
                instance=receipt["instance"], deployment=receipt["plan_sha256"], script=sha(script),
                ssh_key_sha256=sha(options["sshKey"].encode()), devices=devices, rex=options["rex"], tailnet=options["tailnet"],
                tailscaleLogin=options["tailscaleLogin"], ingress="No AWS ingress or network policy changes",
                effect=("Deny new SSH logins, stop selected services and log out of the selected network."
                        if raw is None else "Enable key-only SSH as the factory owner. Treat every key, including a device key, as a "
                        "host administrator. Removing a device key ends all open SSH connections."))
    digest = sha(encode(plan))
    if approval is None:
        return dict(proposal=plan, plan_sha256=digest)
    require(approval == digest, "approval_mismatch")
    # Record intent before the first remote write. An interrupted enrollment can be resumed or withdrawn.
    if not previous or previous["options"] != options:
        save(file, dict(previous or {}, options=options, state="unconfirmed"))
    with tempfile.TemporaryDirectory(dir=path) as tmp:
        private = tmp + "/identity"
        recipient = ""
        if login:
            run(["age-keygen", "-o", private], "age_required")
            recipient = run(["age-keygen", "-y", private], "age_required").decode().strip()
            require(valid(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}", recipient), "invalid_login_recipient")
        reply = observe(c, receipt, options, mode, script, recipient, (previous or {}).get("hostKey", ""))
        sealed = reply.pop("sealed", "")
        if raw is None:
            file.unlink()
            return reply
        if previous and "hostKey" in previous:
            require(reply["hostKey"] == previous["hostKey"], "changed_ssh_host_key")
        save(file, dict(options=options, **reply))
        if sealed:
            require(login and reply["state"] == "pending", "unexpected_login")
            browser(private, sealed)
    return dict(reply, name=path.name, rex=options["rex"], devices=devices, login_opened=bool(sealed),
                next=("Use --login for sign-in. Once connected repeat this approval without --login."
                      if reply["state"] == "pending" else "Pin hostKey and verify SSH from the operator device."))


def readiness(path, c, receipt):
    """Read only the currently managed overlay. Never open a browser from status or MCP."""
    if not (path / "access.json").exists():
        return {}
    saved = read(path / "access.json")
    options = settings(saved["options"])
    try:
        reply = observe(c, receipt, options, "status", SCRIPT.read_bytes(), host_key=saved.get("hostKey", ""))
        require(saved.get("hostKey") == reply["hostKey"], "changed_ssh_host_key")
        state = reply["state"]
    except Invalid:
        state = "unconfirmed"
    result = dict(ssh=state != "unconfirmed")
    if options["rex"]:
        result["rex"] = result["ssh"]
    if options["tailscaleLogin"]:
        result["tailscale"] = None if state == "pending" else state == "ready"
    return result
