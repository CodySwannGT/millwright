"""CI and optional foundation plans. Neither requires a Millwright controller."""
import ipaddress
import re
import time

from factory_common import REGION, SCRIPTS, VERSION, encode, example as host_example, read, require, save, sha, valid
from factory_common import validate as factory_validate
import factory_cloud as cloud

NETWORK = ("account", "region", "az", "subnet", "vpc", "ami", "instanceType", "storageGiB", "bucket", "publicIpv4")
RUNNER = ("slots", "label", "target", "githubParameter", "runnerGroupId", "trustedRepositories")


def example():
    base = host_example("aws")
    return dict({k: base[k] for k in NETWORK}, profile="", provider="aws", slots=2,
                label="private-linux", target="acme/ci-canary", githubParameter="/ci/runner/github-key",
                runnerGroupId=0, trustedRepositories=[])


def validate(raw, kind):
    require(isinstance(raw, dict), "invalid_config")
    if kind == "foundation":
        c = dict({"cidr": "10.76.0.0/20", "publicIpv4": False}, **raw)
        require(set(c) == {"account", "profile", "region", "az", "cidr", "publicIpv4"}
                and type(c["publicIpv4"]) is bool and valid(REGION, c["region"])
                and valid(re.escape(c["region"]) + "[a-z]", c["az"]) and valid("[0-9]{12}", c["account"])
                and valid("[A-Za-z0-9_.-]{1,100}", c["profile"]), "invalid_foundation")
        try:
            network = ipaddress.IPv4Network(c["cidr"])
        except (ValueError, TypeError):
            network = None
        require(network and str(network) == c["cidr"] and network.prefixlen == 20 and any(
            network.subnet_of(ipaddress.IPv4Network(r)) for r in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")),
            "private_ipv4_20_required")
        return c
    require(kind == "ci" and raw.keys() == example().keys() and raw["provider"] == "aws", "invalid_ci_fields")
    c = dict(raw)
    factory_validate({k: c[k] for k in (*NETWORK, "provider", "profile", "slots")})
    require(c["storageGiB"] >= 50, "ci_storage_too_small")
    param = c["githubParameter"]
    require(valid(r"(?:/[a-zA-Z0-9_.-]+){0,15}", param) and len(param) <= 950 and
            not param.lower().startswith(("/aws", "/ssm")) and "." not in param.split("/"), "invalid_parameter")
    require(valid(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,49}", c["label"]) and
            c["label"].lower() not in {"self-hosted", "linux", "windows", "macos", "x64", "arm64"}, "invalid_label")
    target, group, repos = c["target"], c["runnerGroupId"], c["trustedRepositories"]
    require(valid(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(/[a-zA-Z0-9_.-]{1,100})?", target) and
            type(group) is int and isinstance(repos, list), "invalid_ci_target")
    prefix = re.escape(target.split("/")[0]) + "/"
    require(all(valid(prefix + "[a-zA-Z0-9_.-]{1,100}", r) and not r.endswith("/.") for r in repos or [target]),
            "invalid_repository")
    if "/" in target:
        require(group == 0 and not repos, "repo_target_has_no_group")
    else:
        require(group > 1 and 1 <= len(repos) <= 100 and len({x.lower() for x in repos}) == len(repos),
                "restricted_group_and_repository_list_required")
    return c


def foundation_estimate(c):
    if c["publicIpv4"]:
        return dict(monthly_usd=0, scope="No NAT gateway or Elastic IP. Host plan prices public IPv4. "
                    "Excludes egress, S3, governance, security, logging and tax.")
    nat = cloud.price(c, "NAT Gateway", "Hrs", group="NGW:NatGateway")
    ip = cloud.address_price(c)
    return dict(monthly_usd=round(730 * (nat + ip), 2), nat_hourly_usd=nat, ipv4_hourly_usd=ip,
                scope="730 hours. Excludes traffic, NAT processing, S3, governance, security, logging and tax.")


def foundation(path, c):
    cloud.identity(c)
    zones = cloud.aws(c, "ec2", "describe-availability-zones", "--zone-names", c["az"])["AvailabilityZones"]
    require(len(zones) == 1 and zones[0]["ZoneType"] == "availability-zone" and zones[0]["State"] == "available",
            "zone_unavailable")
    if not (path / "cdk/package-lock.json").is_file():
        cloud.prepare_cdk(path)
    fields = {k: v for k, v in c.items() if k != "profile"}
    egress = "internet gateway" if c["publicIpv4"] else "internet gateway, public NAT and address"
    return dict(**cloud.render(path, "foundation", fields), estimate=foundation_estimate(c), deployable=True,
                permissions=[f"CloudFormation, VPC, routes, {egress}, private S3 bucket and policy"],
                resources=["One AZ. Encrypted bucket and bucket policy retained. No workload or IAM roles."])


def runner(path, c):
    host = {k: c[k] for k in RUNNER}
    files = {k: (SCRIPTS / k).read_bytes() for k in ("ushr_bootstrap.sh", "ushr_status.sh")}
    files["host.json"] = encode(dict(host, name=path.name, region=c["region"], appId=0))
    digest = cloud.pack(path, files)
    key = f"millwright-ci/{path.name}/{digest}.tar.gz"
    fields = {k: c[k] for k in (*NETWORK, "githubParameter")}
    template = cloud.render(path, "ci", dict(fields, name=path.name, sha256=digest, key=key))
    p = dict(**template, key=key, bundle=digest, deployable=False,
             estimate=dict(monthly_usd=None, scope="Run ci inspect for live pricing."),
             resources=["Single EC2 with no inbound rules, encrypted temporary root storage, alarm, inactive GitHub runner"],
             permissions=["CloudFormation with IAM, private bundle upload, host read of one object and SSM channels",
                          "SSM operator can administer the host. GitHub enrollment needs a separate approval."])
    if c["publicIpv4"]:
        p["resources"].append("Ephemeral public IPv4 with no inbound rules")
    if c["githubParameter"]:
        p["permissions"].append("Host may read the named GitHub App key parameter from first boot")
    if (path / "inspection.json").exists():
        inspection = read(path / "inspection.json")
        require(inspection["config"] == sha(encode(c)), "refresh_inspection_and_plan")
        p.update(inspection=inspection, estimate=inspection["estimate"],
                 deployable=0 <= time.time() - inspection["observed"] < 86400)
    return p


def plan(path, c):
    kind = "ci" if "githubParameter" in c else "foundation"
    payload = runner(path, c) if kind == "ci" else foundation(path, c)
    p = dict(name=path.name, target=c, kind=kind, version=VERSION, config=sha(encode(c)),
             stack=f"millwright-{kind}-{path.name}", review=str(path / "template.json"), **payload)
    return dict(p, plan_sha256=sha(encode(p)))


def status(c, receipt):
    if "network" in receipt:
        cloud.confirm(c, receipt)
        n = receipt["network"]
        return dict(observed=int(time.time()), stack=receipt["id"], account=c["account"], region=c["region"],
                    az=n["AvailabilityZone"], vpc=n["VpcId"], subnet=n["SubnetId"], bucket=n["Bucket"])
    report = cloud.remote(c, receipt, "/usr/local/sbin/millwright-ushr status")
    require(all(report[k] == c[k] for k in ("target", "label", "slots")), "host_config_mismatch")
    return dict(report, observed=int(time.time()), instance=receipt["instance"])


def activate(path, c, receipt, a):
    require(0 < a.app_id < 2**63 and c["githubParameter"], "app_and_parameter_required")
    report = status(c, receipt)
    require(report["host_ready"] and report["appId"] in (0, a.app_id), "verify_host_before_activation")
    rows = cloud.aws(c, "ssm", "describe-parameters", "--parameter-filters",
                     "Key=Name,Option=Equals,Values=" + c["githubParameter"])["Parameters"]
    require(len(rows) == 1 and rows[0]["Type"] == "SecureString" and
            rows[0].get("KeyId") in (None, "alias/aws/ssm"), "expected_ssm_secure_string_default_key")
    request = dict(instance=receipt["instance"], deployment=receipt["plan_sha256"], appId=a.app_id,
                   parameterVersion=rows[0]["Version"], scope={k: c[k] for k in RUNNER},
                   effect="Enable a GitHub Actions runner scale set. Matching jobs can execute immediately.")
    digest = sha(encode(request))
    preview = path / "activation.json"
    if a.approve is None:
        save(preview, request)
        return dict(request, plan_sha256=digest)
    require(a.approve == digest and read(preview) == request, "approval_mismatch")
    version = int(request["parameterVersion"])
    result = cloud.remote(c, receipt, f"/usr/local/sbin/millwright-ushr activate {a.app_id} {version}")
    require(result["appId"] == a.app_id and result["parameterVersion"] == version and result["activated"],
            "activation_unverified")
    save(path / "status.json", dict(result, observed=int(time.time())))
    return result
