"""Prepare, approve and observe a single, initially inactive gateway on an approved AWS foundation."""
import argparse
import inspect
import ipaddress
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_common import (Invalid, NAME, SCRIPTS, VERSION, directory, encode, lock,
                            private, read, require, save, sha, valid)
import factory_cloud as cloud
from release import inventory
from runner_host import validate as validate_host


def example():
    return dict(foundation="gateway-net", ami="ami-0123456789abcdef0", privateIp="10.76.0.10",
                peers=["10.80.0.12/32"])


def address(text, suffix=""):
    try:
        ip = ipaddress.IPv4Address(text.removesuffix(suffix))
    except (AttributeError, ValueError):
        raise Invalid("invalid_private_address") from None
    require(text == str(ip) + suffix and any(ip in ipaddress.IPv4Network(cidr) for cidr in
            ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")), "invalid_private_address")
    return ip


def checked_plan(path, config, kind):
    p = read(path / "plan.json")
    digest = p.pop("plan_sha256")
    require(digest == sha(encode(p)) and p["name"] == path.name and p["kind"] == kind
            and p["config"] == sha(encode(config)) and p["target"] == config, "plan_changed")
    return dict(p, plan_sha256=digest)


def resolve(base, raw):
    """Resolve only a recorded deployment and bind its approved identity into our registration."""
    require(isinstance(raw, dict) and raw.keys() == example().keys() and valid(NAME, raw["foundation"])
            and valid("ami-(?:[0-9a-f]{8}|[0-9a-f]{17})", raw["ami"]), "invalid_gateway_fields")
    ip = address(raw["privateIp"])
    peers = raw["peers"]
    require(isinstance(peers, list) and 1 <= len(peers) <= 32 and
            len({address(p, "/32") for p in peers}) == len(peers), "unique_private_peers_required")
    path = base / ".foundation" / raw["foundation"]
    require(path.is_dir(), "approved_foundation_required")
    private(path)
    f = validate_host(read(path / "config.json"), "foundation")
    p = checked_plan(path, f, "foundation")
    receipt = read(path / "deployment.json")
    n = receipt["network"]
    require(receipt["plan_sha256"] == p["plan_sha256"] and receipt["config"] == p["config"]
            and receipt["state"] == "running" and n["AvailabilityZone"] == f["az"], "foundation_mismatch")
    vpc = ipaddress.IPv4Network(f["cidr"])
    # The existing foundation creates a private /21 or the next public /24.
    subnet = ipaddress.IPv4Network((vpc[2048], 24) if f["publicIpv4"] else (vpc[0], 21))
    require(subnet[4] <= ip < subnet[-1] and all(address(peer, "/32") not in vpc for peer in peers),
            "expected_usable_host_and_external_peers")
    target = dict(raw, provider="aws", account=f["account"], profile=f["profile"], region=f["region"], az=f["az"],
                  stackId=receipt["id"], foundationApproval=receipt["plan_sha256"], subnetCidr=str(subnet),
                  vpc=n["VpcId"], subnet=n["SubnetId"], bucket=n["Bucket"], publicIpv4=f["publicIpv4"],
                  instanceType="t3a.micro", storageGiB=16)
    return target, receipt


def vacant(base, c):
    for files in ("*/factory.json", ".ci/*/config.json"):
        for file in base.glob(files):
            require(read(file).get("account") != c["account"], "dedicated_gateway_account_required")
    rows = cloud.aws(c, "ec2", "describe-instances", "--filters",
                     "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down")
    require(not rows["Reservations"], "dedicated_gateway_account_required")
    offerings = cloud.aws(c, "ec2", "describe-instance-type-offerings", "--location-type", "availability-zone",
                          "--filters", "Name=location,Values=" + c["az"], "Name=instance-type,Values=t3a.micro")
    require(offerings["InstanceTypeOfferings"], "t3a_micro_unavailable_in_zone")
    sub, = cloud.aws(c, "ec2", "describe-subnets", "--subnet-ids", c["subnet"])["Subnets"]
    require(sub["CidrBlock"] == c["subnetCidr"] and sub["OwnerId"] == c["account"], "subnet_mismatch")
    interfaces = cloud.aws(c, "ec2", "describe-network-interfaces", "--filters",
                           "Name=subnet-id,Values=" + c["subnet"], "Name=addresses.private-ip-address,Values=" + c["privateIp"])
    require(not interfaces["NetworkInterfaces"], "gateway_address_in_use")


def plan(path, c):
    require((path / "prepared.json").exists(), "prepare_gateway_first")
    prepared = read(path / "prepared.json")
    require(prepared["lock"] == sha((SCRIPTS / "aws/package-lock.json").read_bytes()), "prepare_gateway_first")
    feed = path / "linux"
    m = cloud.verify(feed, prepared["signer"])
    package = m["sha256"] + ".tar.gz"
    files = {"feed/" + name: (feed / name).read_bytes() for name in ("stable.json", "stable.sig", "trust.pem", package)}
    require(sha(files["feed/" + package]) == m["sha256"], "linux_package_mismatch")
    files["host.json"] = encode(dict(privateIp=c["privateIp"], version=m["version"], signer=m["signer"],
                                     package=m["sha256"]))
    for script in ("gateway_bootstrap.sh", "release.py"):
        files[script] = (SCRIPTS / script).read_bytes()
    digest = cloud.pack(path, files)
    # Use the foundation's conditional-write protected prefix.
    key = f"millwright/gateway/{path.name}/{digest}.tar.gz"
    args = {k: c[k] for k in ("account", "region", "vpc", "subnet", "ami", "bucket", "publicIpv4", "privateIp", "peers")}
    template = cloud.render(path, "gateway", dict(args, name=path.name, key=key, sha256=digest))
    p = dict(kind="gateway", name=path.name, version=VERSION, stack="millwright-gateway-" + path.name,
             config=sha(encode(c)), target=c, key=key, bundle=digest, signer=m["signer"], package=m["sha256"],
             expires=m["expires"], review=str(path / "template.json"), **template, deployable=False,
             estimate=dict(monthly_usd=None, scope="Run gateway aws inspect for live pricing."),
             permissions=["CloudFormation with IAM, conditional private S3 upload and SSM administration",
                          "Host can fetch the exact install object, signal its stack and use SSM channels"],
             resources=["One EC2, standard CPU credits, disposable encrypted gp3 root, optional public IPv4",
                        "TCP 8443 from the listed private peers only. No routes, credentials or service activation."])
    if (path / "inspection.json").exists():
        inspection = read(path / "inspection.json")
        require(inspection["config"] == p["config"], "refresh_inspection_and_plan")
        p.update(inspection=inspection, estimate=inspection["estimate"],
                 deployable=0 <= time.time() - inspection["observed"] < 86400)
    return dict(p, plan_sha256=sha(encode(p)))


def verify_host(c, instance, group):
    eni, = instance["NetworkInterfaces"]
    require(instance["State"]["Name"] == "running" and instance["ImageId"] == c["ami"]
            and instance["InstanceType"] == c["instanceType"] and not instance.get("KeyName")
            and instance["MetadataOptions"]["HttpTokens"] == "required"
            and instance["MetadataOptions"]["HttpPutResponseHopLimit"] == 1
            and bool(instance.get("PublicIpAddress")) == c["publicIpv4"]
            and eni["PrivateIpAddress"] == c["privateIp"] and eni["SubnetId"] == c["subnet"]
            and eni["VpcId"] == group["VpcId"] == c["vpc"]
            and [g["GroupId"] for g in eni["Groups"]] == [group["GroupId"]], "host_changed")
    peers = []
    for rule in group["IpPermissions"]:
        require(rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"] == 8443
                and not any(rule.get(k) for k in ("Ipv6Ranges", "PrefixListIds", "UserIdGroupPairs")),
                "gateway_ingress_changed")
        peers.extend(r["CidrIp"] for r in rule["IpRanges"])
    require(sorted(peers) == sorted(c["peers"]), "gateway_ingress_changed")


def installed(package, expected):
    """Read-only SSM check. Verify the tree before running the host's status probe."""
    from pathlib import Path
    import subprocess

    prefix = Path("/opt/mw-gateway")
    tree = prefix / "versions" / package
    link = Path("/usr/local/bin/millwright")
    host = json.loads(Path("/etc/mw-gateway/host.json").read_bytes())
    state = json.loads((prefix / "install.json").read_bytes())
    signer = host["signer"]
    require(tree.resolve() == tree and link.is_symlink() and link.resolve() == tree / "bin/millwright"
            and host["package"] == state["installed"] == state["desired"] == package
            and state["channel"] == "stable" and not state.get("switch")
            and signer not in state["revoked"] and sha(state["keys"][signer].encode()) == signer,
            "gateway installation changed")
    require(sha(encode([host["version"], signer, state["sequence"], inventory(tree)])) == expected,
            "gateway inventory changed")
    pid = subprocess.check_output(["systemctl", "show", "--property=MainPID", "--value",
                                   "mw-gateway.service"], text=True).strip()
    if pid != "0":
        args = (Path("/proc") / str(int(pid)) / "cmdline").read_bytes().split(b"\0")
        require(bytes(tree / "scripts/gateway.py") in args, "gateway restart required")


def probe(pin):
    command = "/usr/local/sbin/mw-gateway-status"
    if not pin:
        return command
    import release
    # Carry the operator's trusted inventory implementation, never import the target tree as root.
    code = "\n".join(inspect.getsource(f) for f in
                     (release.require, release.encode, release.sha, inventory, installed))
    expected = sha(encode(["millwright " + pin["version"], pin["signer"], pin["sequence"], pin["files"]]))
    require(valid("[a-f0-9]{64}", pin["package"]), "invalid_gateway_receipt")
    return ("set -eu\n/usr/bin/python3 -IB - <<'PY'\nimport hashlib, json\n" + code
            + f"\ninstalled('{pin['package']}', '{expected}')\nPY\nexec " + command)


def identity(state):
    return sha(encode([state["instance"], state["privateIp"], state["public"], state["certificate"]]))


def status(c, receipt, pin=None):
    require(receipt["private_ip"] == c["privateIp"], "host_changed")
    reservation, = cloud.aws(c, "ec2", "describe-instances", "--instance-ids", receipt["instance"])["Reservations"]
    instance, = reservation["Instances"]
    require(reservation["OwnerId"] == c["account"] and instance["InstanceId"] == receipt["instance"], "host_changed")
    sg, = instance["SecurityGroups"]
    group, = cloud.aws(c, "ec2", "describe-security-groups", "--group-ids", sg["GroupId"])["SecurityGroups"]
    verify_host(c, instance, group)
    r = cloud.remote(c, receipt, probe(pin))
    require(r["privateIp"] == c["privateIp"] and r["version"] == "millwright " + (pin or receipt)["version"]
            and r["bws"] == "bws 2.1.0" and r["host_ready"] is True, "host_config_mismatch")
    require(set(r) == {"host_ready", "active", "enabled", "privateIp", "public", "certificate", "version", "bws"}
            and type(r["active"]) is type(r["enabled"]) is bool and valid(r"MCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=", r["public"])
            and valid(r"-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]{128,4096}-----END CERTIFICATE-----\n", r["certificate"]),
            "invalid_gateway_status")
    result = dict(r, observed=int(time.time()), instance=receipt["instance"])
    if pin:
        require(identity(result) == pin["identity_sha256"], "gateway_identity_changed")
        result.update(package=pin["package"], reconciliation=pin["plan_sha256"])
    return result


def reconcile(a, path, c, p, receipt):
    """Pin an observed signed upgrade without mutating the deployment or the host."""
    file = path / "reconciliation.json"
    old = read(file) if file.exists() else None
    if old is None and a.op != "reconcile":
        return None
    anchor = dict(instance=receipt["instance"], account=c["account"], region=c["region"],
                  deployment_sha256=sha(encode(receipt)), original_plan_sha256=p["plan_sha256"], signer=p["signer"])
    if old is not None:
        digest = old.pop("plan_sha256")
        require(digest == sha(encode(old)) and all(old[k] == v for k, v in anchor.items()), "invalid_gateway_receipt")
        old["plan_sha256"] = digest
    if a.op != "reconcile":
        return old
    meta = cloud.verify(a.feed, p["signer"])
    require(sha((a.feed / (meta["sha256"] + ".tar.gz")).read_bytes()) == meta["sha256"], "linux_package_mismatch")
    require(valid("[a-f0-9]{64}", meta["files"]) and type(meta["sequence"]) is int
            and meta["sequence"] > 0, "invalid_linux_inventory")

    def principal(arn):
        return arn.rsplit("/", 1)[0] if ":assumed-role/" in arn else arn

    who = cloud.identity(c)
    require(principal(who["caller"]) == principal(p["inspection"]["caller"]), "gateway_operator_changed")
    previous = old["identity_sha256"] if old else identity(read(path / "status.json"))
    value = dict(anchor, identity_sha256=previous, version=VERSION, files=meta["files"],
                 package=meta["sha256"], sequence=meta["sequence"])
    value["plan_sha256"] = sha(encode(value))
    if old != value:
        prior = old or receipt
        require(tuple(map(int, VERSION.split("."))) > tuple(map(int, prior["version"].split(".")))
                and value["sequence"] > prior.get("sequence", 0), "gateway_rollback")
    require(a.approve is None or a.approve == value["plan_sha256"], "approval_mismatch")
    return value


def operate(a, path):
    config = path / "config.json"
    if a.op in ("show", "steps"):
        return read(path / ("plan.json" if a.op == "show" else "status.json"))
    raw = read(a.config) if a.op == "init" else {k: v for k, v in read(config).items() if k in example()}
    c, foundation = resolve(path.parent.parent, raw)
    if a.op == "init":
        if config.exists():
            require(read(config) == c, "registration_conflict")
        else:
            save(config, c)
        return dict(name=a.name, target=c, next="prepare")
    require(read(config) == c, "registration_conflict")
    intent = path / "intent.json"
    if a.op in ("prepare", "inspect", "plan"):
        require(not intent.exists(), "use_show_to_review_prior_intent")
        if a.op == "prepare":
            return cloud.prepare(path, a)
        if a.op == "inspect":
            cloud.confirm(c, foundation)
            vacant(path.parent.parent, c)
            return cloud.inspect(path, c)
        p = plan(path, c)
        save(path / "plan.json", p)
        return p
    p = checked_plan(path, c, "gateway")
    receipt = path / "deployment.json"
    digest = p["plan_sha256"]
    if a.op == "deploy":
        require(a.approve == digest, "approval_mismatch")
        if receipt.exists():
            previous = read(receipt)
            require(previous["plan_sha256"] == digest, "existing_deployment")
            return dict(previous, replayed=True, next="Run status for live readiness.")
        require(p["deployable"], "refresh_inspection_and_plan")
        require(intent.exists() or p == plan(path, c), "plan_changed")
        cloud.confirm(c, foundation)
        if not intent.exists() or not cloud.stack(c, p["stack"]):
            vacant(path.parent.parent, c)
            require(p["expires"] > time.time() + 3600, "incompatible_or_expiring_linux_feed")
        result = cloud.deploy(path, c, p)
        require(result["private_ip"] == c["privateIp"], "host_changed")
        result.update(plan_sha256=digest, version=p["version"], config=p["config"], deployed=int(time.time()))
        save(receipt, result)
        return result
    prior = read(receipt)
    require(prior["plan_sha256"] == digest and prior["version"] == p["version"], "receipt_mismatch")
    cloud.confirm(c, foundation)
    pin = reconcile(a, path, c, p, prior)
    result = status(c, prior, pin)
    if a.op == "reconcile":
        if a.approve is None:
            return pin
        save(path / "reconciliation.json", pin)
    save(path / "status.json", result)
    if a.op in ("policy", "enroll", "activate"):
        import gateway_service
        return gateway_service.operate(a, path, c, prior, result)
    return result


def main():
    parser = argparse.ArgumentParser(prog="millwright gateway aws", description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="op", required=True)
    sub.add_parser("example")
    sub.add_parser("list")
    for op in ("init", "prepare", "inspect", "plan", "deploy", "show", "steps", "status", "reconcile",
               "policy", "enroll", "activate"):
        cmd = sub.add_parser(op, allow_abbrev=False)
        cmd.add_argument("name")
        if op in ("init", "policy"):
            cmd.add_argument("--config", type=Path, required=True)
        elif op == "prepare":
            cmd.add_argument("--feed", type=Path)
            cmd.add_argument("--signer")
        elif op == "reconcile":
            cmd.add_argument("--feed", type=Path, required=True, help="Signed Linux package already installed on the gateway")
            cmd.add_argument("--approve", help="Record the reviewed package after fresh host verification")
        elif op in ("deploy", "enroll", "activate"):
            cmd.add_argument("--approve", required=True)
            if op == "enroll":
                cmd.add_argument("--github", action="store_true", help="Enroll the separate App signing vault")
    a = parser.parse_args()
    if a.op == "example":
        return example()
    base = directory() / ".gateway"
    base.mkdir(mode=0o700, exist_ok=True)
    private(base)
    if a.op == "list":
        return sorted(x.name for x in base.iterdir() if valid(NAME, x.name) and not x.is_symlink()
                      and (x / "config.json").is_file())
    require(valid(NAME, a.name), "invalid_name")
    path = base / a.name
    if a.op == "init":
        path.mkdir(mode=0o700, exist_ok=True)
    require(path.is_dir(), "unknown_registration")
    private(path)
    fd = lock(path)
    try:
        return operate(a, path)
    finally:
        os.close(fd)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(dict(schema=1, ok=True, result=main()), indent=2))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Invalid) else "operator_input_or_transport_error"
        print(json.dumps(dict(schema=1, ok=False, reason=reason)))
        sys.exit(2)
