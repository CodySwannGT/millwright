"""Optional AWS adapter. CDK only synthesizes. An approved, immutable template creates one stack."""

from datetime import datetime
import gzip
import io
import json
import os
import base64
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request

from factory_common import (Invalid, SCRIPTS, SIGNER, VERSION, encode, read, require, run, save, sha, valid)


def aws(c, service, verb, *args, region=None, absent=None):
    cmd = ["aws", "--no-cli-pager", "--output", "json", "--region", region or c["region"]]
    if c.get("profile"):
        cmd.extend(["--profile", c["profile"]])
    env = dict(os.environ, AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true", AWS_CLI_AUTO_PROMPT="off",
               AWS_EC2_METADATA_DISABLED="true", AWS_PAGER="")
    for k in list(env):
        if k.startswith("AWS_ENDPOINT_URL"):
            del env[k]
    try:
        p = subprocess.run([*cmd, service, verb, *args], env=env, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        raise Invalid("aws_cli_missing_or_timeout") from None
    if p.returncode:
        if absent and absent in p.stderr:
            return None
        raise Invalid("aws_" + verb.replace("-", "_") + "_failed")
    return json.loads(p.stdout or b"{}")


def identity(c):
    data = aws(c, "sts", "get-caller-identity")
    require(data["Account"] == c.get("account", data["Account"]), "aws_account_mismatch")
    return dict(account=data["Account"], caller=data["Arn"])


def ubuntu(c):
    args = ["--owners", "099720109477", "--filters",
            "Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*",
            "Name=architecture,Values=x86_64", "Name=state,Values=available"]
    if c.get("ami"):
        args.extend(["--image-ids", c["ami"]])
    images = aws(c, "ec2", "describe-images", *args)["Images"]
    require(images, "no_matching_canonical_ubuntu_image")
    return max(images, key=lambda x: x["CreationDate"])["ImageId"]


def children(c, parent):
    # Explore one level at a time. Account records also contain email addresses.
    ous = aws(c, "organizations", "list-organizational-units-for-parent", "--parent-id", parent)
    accounts = aws(c, "organizations", "list-accounts-for-parent", "--parent-id", parent)
    return dict(parent=parent,
                units=[dict(id=o["Id"], name=o["Name"]) for o in ous["OrganizationalUnits"]],
                accounts=[dict(id=a["Id"], name=a["Name"], state=a.get("State")) for a in accounts["Accounts"]])


def governance(c):
    zones = aws(c, "controltower", "list-landing-zones")["landingZones"]
    if not zones:
        return dict(landing_zone=None, baselines=None)
    zone, = zones
    lz = aws(c, "controltower", "get-landing-zone", "--landing-zone-identifier", zone["arn"])["landingZone"]
    names = {b["arn"]: b["name"] for b in aws(c, "controltower", "list-baselines")["baselines"]}
    enabled = aws(c, "controltower", "list-enabled-baselines", "--include-children")["enabledBaselines"]
    return dict(landing_zone=dict(status=lz["status"], drift=lz.get("driftStatus", {}).get("status"),
                                  regions=lz.get("manifest", {}).get("governedRegions"),
                                  auto_enrollment="INHERITANCE_DRIFT" in lz.get("remediationTypes", [])),
                baselines=[baseline(b, names) for b in enabled])


def baseline(row, names):
    drift = row.get("driftStatusSummary", {}).get("types", {}).get("inheritance", {})
    return dict(target=row["targetIdentifier"].rsplit("/", 1)[-1],
                name=names.get(row["baselineIdentifier"], row["baselineIdentifier"]),
                status=row["statusSummary"]["status"], inheritance_drift=drift.get("status"))


def discover(c, scope="resources", parent=None):
    who = identity(c)
    if scope != "resources":
        # Private, live observations only. Even the session ARN may identify an individual.
        result = dict(scope=scope, account=who["account"], region=c["region"], observed=int(time.time()))
        if scope == "organization":
            org = aws(c, "organizations", "describe-organization")["Organization"]
            if not parent:
                root, = aws(c, "organizations", "list-roots")["Roots"]
                parent = root["Id"]
            result.update(organization=org["Id"], management=org["MasterAccountId"], **children(c, parent))
        elif scope == "control-tower":
            result.update(governance(c))
        else:
            require(scope == "identity", "invalid_scope")
        return result
    rows = aws(c, "ec2", "describe-subnets")["Subnets"]
    return dict(**who, region=c["region"], ami=ubuntu(c),
                candidates=[dict(vpc=r["VpcId"], subnet=r["SubnetId"], az=r["AvailabilityZone"])
                            for r in rows if not r["MapPublicIpOnLaunch"] and r["State"] == "available"],
                buckets=[b["Name"] for b in aws(c, "s3api", "list-buckets")["Buckets"]],
                next="Verify private routing, outbound connectivity and bucket ownership before selection.")


def price(c, family, unit, service="AmazonEC2", **fields):
    filters = [dict(Type="TERM_MATCH", Field=k, Value=v)
               for k, v in dict(regionCode=c["region"], **fields).items()]
    rows = aws(c, "pricing", "get-products", "--service-code", service, "--filters",
               encode(filters).decode(), region="us-east-1")["PriceList"]
    prices = set()
    for item in rows:
        r = json.loads(item) if isinstance(item, str) else item
        if family and r["product"].get("productFamily") != family:
            continue
        for term in r["terms"]["OnDemand"].values():
            for dim in term["priceDimensions"].values():
                if dim["unit"] == unit and dim["beginRange"] == "0":
                    prices.add(float(dim["pricePerUnit"]["USD"]))
    require(len(prices) == 1 and min(prices) > 0, "ambiguous_price")
    return prices.pop()


def address_price(c):
    return price(c, None, "Hrs", service="AmazonVPC", group="VPCPublicIPv4Address",
                 groupDescription="Hourly charge for In-use Public IPv4 Addresses")


# Published baseline per vCPU of T3 and T3a sizes. A host in unlimited mode pays for use above it.
BASELINE = dict(nano=0.05, micro=0.10, small=0.20, medium=0.20, large=0.30, xlarge=0.40, **{"2xlarge": 0.40})


def surplus(c, cpus):
    """The most that unlimited CPU credits can add in 730 hours: every vCPU busy all month, less the baseline."""
    family, size = c["instanceType"].split(".")
    credit = price(c, "CPU Credits", "vCPU-Hours", operatingSystem="Linux", instance=family.upper())
    return credit, round(730 * cpus * (1 - BASELINE[size]) * credit, 2)


def estimate(c, cpus=None):
    disk = c["storageGiB"] + (0 if "githubParameter" in c or "peers" in c else 60)
    scope = (f"730 h Linux shared on-demand plus {disk} GiB single-AZ gp3. "
             "Excludes snapshots, traffic, NAT, S3, monitoring, agent usage, tax and discounts.")
    hourly = price(c, "Compute Instance", "Hrs", instanceType=c["instanceType"], operatingSystem="Linux",
                   tenancy="Shared", preInstalledSw="NA", capacitystatus="Used", licenseModel="No License required")
    storage = price(c, "Storage", "GB-Mo", volumeApiName="gp3", ebsAzConfiguration="single-az")
    address = address_price(c) if c.get("publicIpv4") else 0
    if address:
        scope += " Includes 730 hours of in-use public IPv4."
    row = dict(scope=scope, hourly_usd=hourly, gib_month_usd=storage, ipv4_hourly_usd=address,
               monthly_usd=round(730 * (hourly + address) + disk * storage, 2))
    if c.get("cpuCredits") == "unlimited":
        credit, most = surplus(c, cpus)
        row.update(cpu_credit_vcpu_hour_usd=credit, surplus_ceiling_usd=most,
                   scope=scope + f" Unlimited CPU credits add up to {most} USD when every vCPU stays busy all month.")
    return row


def target(c):
    who = identity(c)
    subnet, = aws(c, "ec2", "describe-subnets", "--subnet-ids", c["subnet"])["Subnets"]
    require(subnet["VpcId"] == c["vpc"] and subnet["AvailabilityZone"] == c["az"]
            and not subnet["MapPublicIpOnLaunch"] and not subnet.get("AssignIpv6AddressOnCreation") and subnet["State"] == "available"
            and subnet["AvailableIpAddressCount"] > 0, "subnet_mismatch")
    if c.get("publicIpv4"):
        routes = aws(c, "ec2", "describe-route-tables", "--filters",
                     "Name=association.subnet-id,Values=" + c["subnet"])["RouteTables"]
        require(any(r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("State") == "active"
                    and r.get("GatewayId", "").startswith("igw-") for t in routes for r in t["Routes"]),
                "explicit_internet_gateway_route_required")
    require(ubuntu(c) == c["ami"], "image_mismatch")
    info, = aws(c, "ec2", "describe-instance-types", "--instance-types", c["instanceType"])["InstanceTypes"]
    require("x86_64" in info["ProcessorInfo"]["SupportedArchitectures"] and info["Hypervisor"] == "nitro",
            "x86_64_nitro_required")
    location = aws(c, "s3api", "get-bucket-location", "--bucket", c["bucket"],
                   "--expected-bucket-owner", c["account"])["LocationConstraint"] or "us-east-1"
    require(("eu-west-1" if location == "EU" else location) == c["region"], "bucket_region_mismatch")
    block = aws(c, "s3api", "get-public-access-block", "--bucket", c["bucket"],
                "--expected-bucket-owner", c["account"])["PublicAccessBlockConfiguration"]
    require(all(block.get(k) is True for k in ("BlockPublicAcls", "BlockPublicPolicy",
                                               "IgnorePublicAcls", "RestrictPublicBuckets")), "private_bucket_required")
    if c.get("tailscaleParameter"):
        params = aws(c, "ssm", "describe-parameters", "--parameter-filters",
                     "Key=Name,Option=Equals,Values=" + c["tailscaleParameter"])["Parameters"]
        require(len(params) == 1 and params[0]["Type"] == "SecureString" and
                params[0].get("KeyId") in (None, "alias/aws/ssm"), "expected_ssm_secure_string_default_key")
        who["parameter_version"] = params[0]["Version"]
    return dict(**who, memory_mib=info["MemoryInfo"]["SizeInMiB"], cpus=info["VCpuInfo"]["DefaultVCpus"],
                config=sha(encode(c)), estimate=estimate(c, info["VCpuInfo"]["DefaultVCpus"]))


def inspect(path, c):
    result = dict(**target(c), observed=int(time.time()))
    save(path / "inspection.json", result)
    return result


def fetch(name):
    url = "https://github.com/CodySwannGT/millwright/releases/download/v" + VERSION + "/" + name
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read(256 * 1024**2 + 1)
            require(r.geturl().startswith("https://") and len(data) <= 256 * 1024**2, "invalid_download")
            return data
    except OSError:
        raise Invalid("linux_release_unavailable") from None


def verify(feed, signer):
    require(sha((feed / "trust.pem").read_bytes()) == signer, "untrusted_linux_signer")
    run(["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", feed / "trust.pem",
         "-in", feed / "stable.json", "-sigfile", feed / "stable.sig"], "bad_linux_signature")
    meta = read(feed / "stable.json")
    require(meta["host"] == "Linux-x86_64" and meta["schema"] == 1 and meta["signer"] == signer
            and meta["channel"] == "stable" and not meta["dirty"] and meta["expires"] > time.time() + 3600
            and meta["version"] == "millwright " + VERSION and valid("[a-f0-9]{64}", meta["sha256"]),
            "incompatible_or_expiring_linux_feed")
    return meta


def prepare(path, args):
    require(bool(args.feed) == bool(args.signer), "private_feed_and_signer_required_together")
    signer = args.signer or SIGNER
    feed = path / "linux"
    feed.mkdir(exist_ok=True)
    for name in ["trust.pem", "stable.json", "stable.sig"]:
        save(feed / name, (args.feed / name).read_bytes() if args.feed else
             fetch(name if name == "trust.pem" else "linux-x86_64-" + name))
    meta = verify(feed, signer)
    asset = meta["sha256"] + ".tar.gz"
    data = (args.feed / asset).read_bytes() if args.feed else fetch(asset)
    require(sha(data) == meta["sha256"], "linux_package_mismatch")
    save(feed / asset, data)
    prepared = prepare_cdk(path)
    save(path / "prepared.json", dict(signer=signer, **prepared))
    return dict(package=meta["sha256"], signer=signer, expires=meta["expires"], next="inspect")


def prepare_cdk(path):
    cdk = path / "cdk"
    cdk.mkdir(exist_ok=True)
    for name in ["package.json", "package-lock.json"]:
        shutil.copyfile(SCRIPTS / "aws" / name, cdk / name)
    run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline"], "install_cdk_failed",
        cwd=cdk, timeout=480)
    return dict(lock=sha((cdk / "package-lock.json").read_bytes()))


def bundle(path, c, signer):
    feed = path / "linux"
    meta = verify(feed, signer)
    package = meta["sha256"] + ".tar.gz"
    host = {k: c[k] for k in ("region", "slots", "agents", "rex", "backupRecipient", "tailscaleParameter", "sshKey")}
    files = {"host.json": encode(dict(host, name=path.name))}
    for name in ("aws_bootstrap.sh", "aws_access.sh", "aws_backup.py", "provision.py", "release.py"):
        files[name] = (SCRIPTS / name).read_bytes()
    files["ebs.py"] = (SCRIPTS.parent / "engine/ebs.py").read_bytes()
    for filename in ("trust.pem", "stable.json", "stable.sig", package):
        files["feed/" + filename] = (feed / filename).read_bytes()
    require(sha(files["feed/" + package]) == meta["sha256"], "linux_package_mismatch")
    return pack(path, files), meta


def pack(path, files):
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, filename="", compresslevel=9) as z, tarfile.open(fileobj=z, mode="w|") as tar:
        for name, data in sorted(files.items()):
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    save(path / "bundle.tar.gz", out.getvalue())
    return sha(out.getvalue())


def synth(path, c):
    require((path / "prepared.json").exists(), "run_factory_prepare")
    prepared = read(path / "prepared.json")
    require(prepared["lock"] == sha((SCRIPTS / "aws/package-lock.json").read_bytes()), "run_factory_prepare")
    if c["sshKey"]:
        raw = base64.b64decode(c["sshKey"].split()[1], validate=True)
        require(raw[:19] == bytes.fromhex("0000000b7373682d6564323535313900000020") and len(raw)==51,
                "invalid_ssh_key")
    if c["backupRecipient"]:
        run(["age", "-r", c["backupRecipient"]], "invalid_age_recipient_or_missing_age", input=b"")
    digest, meta = bundle(path, c, prepared["signer"])
    key = f"millwright/{path.name}/{digest}.tar.gz"
    fields = {k: c[k] for k in ("account", "region", "vpc", "subnet", "az", "ami", "instanceType",
                                "storageGiB", "bucket", "tailscaleParameter", "sshKey")}
    fields["publicIpv4"] = c.get("publicIpv4", False)
    fields["cpuCredits"] = c.get("cpuCredits", "standard")
    template = render(path, "stack", dict(fields, name=path.name, sha256=digest, key=key))
    return dict(key=key, bundle=digest, package=meta["sha256"], signer=meta["signer"],
                expires=meta["expires"], stack="millwright-" + path.name, **template)


def render(path, component, fields, out="template.json"):
    cdk = path / "cdk"
    require((cdk / "package-lock.json").is_file() and
            (cdk / "package-lock.json").read_bytes() == (SCRIPTS / "aws/package-lock.json").read_bytes(),
            "prepare_cdk_required")
    shutil.copyfile(SCRIPTS / "aws" / (component + ".cjs"), cdk / "stack.cjs")
    save(cdk / "input.json", fields)
    run(["node", "stack.cjs", "input.json", "stack.json"], "cdk_synthesis_failed", cwd=cdk,
        env=dict(PATH=os.environ["PATH"], HOME=str(cdk), AWS_EC2_METADATA_DISABLED="true"))
    template = read(cdk / "stack.json")
    require(len(encode(template)) <= 51200, "template_too_large")
    save(path / out, encode(template))
    return dict(template_sha256=sha(encode(template)),
                resource_types=sorted(r["Type"] for r in template["Resources"].values()))


def stack(c, name):
    data = aws(c, "cloudformation", "describe-stacks", "--stack-name", name, absent=b"does not exist")
    return data["Stacks"][0] if data else None


def owned(row, approval):
    tags = {t["Key"]: t["Value"] for t in row.get("Tags", [])}
    require(tags.get("MillwrightPlan") == approval, "stack_ownership_mismatch")
    return row["StackId"]


def upload(path, c, p):
    require(sha((path / "bundle.tar.gz").read_bytes()) == p["bundle"], "plan_changed")
    args = ["--bucket", c["bucket"], "--expected-bucket-owner", c["account"], "--key", p["key"]]
    result = aws(c, "s3api", "put-object", *args, "--body", str(path / "bundle.tar.gz"),
                 "--if-none-match", "*", "--server-side-encryption", "AES256",
                 "--checksum-algorithm", "SHA256", absent=b"PreconditionFailed")
    if result is None:
        # An earlier upload may have completed before the client disconnected.
        with tempfile.TemporaryDirectory(dir=path) as td:
            dest = Path(td) / "check"
            aws(c, "s3api", "get-object", *args, str(dest))
            require(sha(dest.read_bytes()) == p["bundle"], "s3_object_conflict")


def deploy(path, c, p):
    # Persist intent before a write. Never infer consent to replace a stack or volume.
    intent = path / "intent.json"
    request = p["plan_sha256"]
    name = p["stack"]
    identity(c)
    prior = read(intent) if intent.exists() else None
    require(not prior or prior["plan_sha256"] == request, "reconcile_prior_deployment")
    remote = stack(c, prior.get("id", name) if prior else name)
    if not remote:
        require(not prior or not prior.get("id"), "recorded_stack_unavailable")
        if p.get("kind") != "foundation":
            snapshot = dict(p["inspection"])
            observed = snapshot.pop("observed")
            require(0 <= time.time() - observed < 86400 and target(c) == snapshot, "refresh_inspection_and_plan")
        template = (path / "template.json").read_bytes()
        require(sha(template) == p["template_sha256"], "plan_changed")
        save(intent, dict(plan_sha256=request))
        if p.get("kind") != "foundation":
            upload(path, c, p)
        result = aws(c, "cloudformation", "create-stack", "--stack-name", name, "--template-body",
                     template.decode(), "--capabilities", "CAPABILITY_IAM", "--enable-termination-protection",
                     "--client-request-token", "mw-" + request, "--tags", "Key=MillwrightPlan,Value=" + request)
        stack_id = result["StackId"]
    else:
        require(prior, "existing_stack")
        stack_id = owned(remote, request)
    save(intent, dict(plan_sha256=request, id=stack_id))
    for _ in range(150):
        row = stack(c, stack_id)
        if row:
            require(owned(row, request) == stack_id, "stack_changed")
            if row["StackStatus"] == "CREATE_COMPLETE":
                outputs = {k["OutputKey"]: k["OutputValue"] for k in row["Outputs"]}
                if p.get("kind") == "foundation":
                    return dict(state="running", id=stack_id, network=outputs)
                return dict(state="running", id=stack_id, instance=outputs["InstanceId"],
                            volume=outputs.get("VolumeId") if p.get("kind") in ("ci", "gateway") else outputs["VolumeId"],
                            private_ip=outputs["PrivateIp"])
            require(row["StackStatus"] == "CREATE_IN_PROGRESS", "inspect_cloudformation_events_before_retry")
        time.sleep(20)
    raise Invalid("stack_pending_resume_same_plan")


def confirm(c, receipt):
    identity(c)
    row = stack(c, receipt["id"])
    require(row and owned(row, receipt["plan_sha256"]) == receipt["id"] and
            row["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE"), "stack_not_ready")
    outputs = {k["OutputKey"]: k["OutputValue"] for k in row["Outputs"]}
    if "network" in receipt:
        require(receipt["network"] == outputs, "network_changed")
    else:
        require(outputs["InstanceId"] == receipt["instance"] and outputs.get("VolumeId") == receipt["volume"],
                "host_changed")


def snapshots(c, receipt):
    result = aws(c, "ec2", "describe-snapshots", "--owner-ids", c["account"], "--filters",
                 "Name=volume-id,Values=" + receipt["volume"], "Name=status,Values=completed",
                 "Name=tag:MillwrightBackup,Values=" + receipt["id"])
    return any(s["Encrypted"] and
               0 <= time.time() - datetime.fromisoformat(s["StartTime"]).timestamp() < 36 * 3600
               for s in result["Snapshots"])


def remote(c, receipt, command, *, dispatched=None):
    confirm(c, receipt)
    run_id = aws(c, "ssm", "send-command", "--instance-ids", receipt["instance"], "--document-name",
                 "AWS-RunShellScript", "--parameters", encode({"commands": [command]}).decode(),
                 "--comment", "Millwright operator")["Command"]["CommandId"]
    if dispatched:
        dispatched(run_id)
    return remote_result(c, receipt, run_id)


def remote_result(c, receipt, run_id):
    """Inspect an existing invocation. This path can never submit a command."""
    row = remote_invocation(c, receipt, run_id)
    require(row["Status"] == "Success", "ssm_operation_failed")
    return json.loads(row["StandardOutputContent"])


def remote_invocation(c, receipt, run_id):
    for _ in range(90):
        r = aws(c, "ssm", "get-command-invocation", "--command-id", run_id, "--instance-id",
                receipt["instance"], absent=b"InvocationDoesNotExist")
        if r and r["Status"] not in ("Pending", "InProgress", "Delayed"):
            return r
        time.sleep(2)
    raise Invalid("ssm_outcome_unknown")
