"""Plan and reconcile a same-region private host route to a dedicated credential gateway."""

import argparse
import inspect
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import factory_cloud as cloud
from factory_common import Invalid, NAME, REGION, directory, encode, lock, private, read, require, save, sha, valid

SIDES = ("from", "gateway")
PRIVATE = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def ci_rule(ip, path="/etc/millwright-ushr/guard.nft"):
    """Self-contained SSM payload. Preserve the live table, including unrelated rules and counters."""
    import fcntl
    import os
    from pathlib import Path
    import re
    import subprocess
    import tempfile

    def check(ok):
        if not ok:
            raise SystemExit("Unexpected runner guard")

    def cmd(*args, data=None):
        return subprocess.run(args, input=data, text=True, capture_output=True, check=True, timeout=10).stdout

    def live():
        table = cmd("nft", "-n", "-a", "list", "table", "inet", "ushr")
        check(all(table.count(x) >= 2 for x in ("169.254.169.254", "fd00:ec2::254", "ushr-jobs")))
        chain = cmd("nft", "-n", "-a", "list", "chain", "inet", "ushr", "forward")
        rules = [re.split(r"\s+# handle\s+", line.strip()) for line in chain.splitlines()]
        anchors = [i for i, parts in enumerate(rules) if parts[0].startswith(anchor)
                   and "10.0.0.0" in parts[0] and parts[0].endswith(" drop")]
        check(len(anchors) == 1)
        index = anchors[0]
        check(len(rules[index]) == 2 and rules[index][1].isdigit())
        positions = [i for i, parts in enumerate(rules) if parts[0] == exception]
        check(not positions or len(positions) == 1 and positions[0] < index)
        return None if positions else rules[index][1]

    guard = Path(path)
    check(guard.is_file() and not guard.is_symlink())
    cmd("systemctl", "is-active", "--quiet", "ushr-guard.service")
    with (guard.parent / ".link.lock").open("a") as mutex:
        fcntl.flock(mutex, fcntl.LOCK_EX)
        anchor = 'iifname "ushr-jobs" ip daddr {'
        exception = f'iifname "ushr-jobs" ip daddr {ip} tcp dport 8443 accept'
        before = guard.read_text()
        check(before.count(anchor) == 1 and before.index("chain forward {") < before.index(anchor))
        line = "    " + anchor
        check(line in before and re.search(r'ip daddr \{ 10\.0\.0\.0/8, .*\} drop', before))
        handle = live()
        if exception not in before:
            after = before.replace(line, "    " + exception + "\n" + line)
            with tempfile.TemporaryDirectory(dir=guard.parent) as tmp:
                candidate = Path(tmp) / "guard.nft"
                with candidate.open("w") as f:
                    f.write(after)
                    f.flush()
                    os.fsync(f.fileno())
                cmd("nft", "-c", "-f", str(candidate))
                check(guard.read_text() == before)
                os.replace(candidate, guard)
        if handle:
            cmd("nft", "-f", "-", data=f"insert rule inet ushr forward position {handle} {exception}\n")
        check(live() is None and guard.read_text().count("    " + exception + "\n") == 1)
        cmd("systemctl", "is-active", "--quiet", "ushr-guard.service")
        print("verified")


def command(ip):
    return "python3 -IB - <<'PY'\n" + inspect.getsource(ci_rule) + f"\nci_rule('{IPv4Address(ip)}')\nPY"


def validate(c):
    require(isinstance(c, dict) and {"from", "gateway", "source"} <= set(c) <=
            {"from", "gateway", "source", "ciGuard"} and c["source"] in ("factory", "ci")
            and type(c.get("ciGuard", False)) is bool and (not c.get("ciGuard") or c["source"] == "ci"),
            "invalid_gateway_link")
    for key in SIDES:
        row = c[key]
        require(isinstance(row, dict) and set(row) == {"profile", "account", "region", "vpc", "instance"}
                and valid("[a-zA-Z0-9_.-]{1,100}", row["profile"]) and valid(REGION, row["region"])
                and valid("[0-9]{12}", row["account"]) and valid("vpc-[0-9a-f]{17}", row["vpc"])
                and valid("i-[0-9a-f]{17}", row["instance"]), "invalid_target")
    a, b = c["from"], c["gateway"]
    require(a["region"] == b["region"] and a["account"] != b["account"] and a["vpc"] != b["vpc"],
            "same_region_distinct_accounts_required")


def route_table(tables, subnet):
    explicit, main = [], []
    for table in tables:
        for a in table["Associations"]:
            if a.get("SubnetId") == subnet or a.get("Main"):
                require(a["AssociationState"]["State"] == "associated", "route_table_changing")
                (explicit if a.get("SubnetId") == subnet else main).append(table)
    choices = explicit or main
    require(len(choices) == 1, "ambiguous_route_table")
    return choices[0]


def endpoint(c):
    who = cloud.identity(c)
    reservations = cloud.aws(c, "ec2", "describe-instances", "--instance-ids", c["instance"])["Reservations"]
    reservation, = reservations
    host, = reservation["Instances"]
    require(reservation["OwnerId"] == c["account"] and host["InstanceId"] == c["instance"]
            and host["VpcId"] == c["vpc"] and host["State"]["Name"] == "running", "wrong_instance")
    vpc, = cloud.aws(c, "ec2", "describe-vpcs", "--vpc-ids", c["vpc"])["Vpcs"]
    blocks = vpc["CidrBlockAssociationSet"]
    require(vpc["OwnerId"] == c["account"] and vpc["VpcId"] == c["vpc"] and vpc["State"] == "available"
            and blocks and all(x["CidrBlockState"]["State"] == "associated" for x in blocks),
            "wrong_vpc")
    cidrs = sorted(b["CidrBlock"] for b in blocks)
    ip = IPv4Address(host["PrivateIpAddress"])
    require(any(ip in n for n in PRIVATE) and any(ip in IPv4Network(n) for n in cidrs), "private_ip_required")
    tables = cloud.aws(c, "ec2", "describe-route-tables", "--filters",
                       "Name=vpc-id,Values=" + c["vpc"])["RouteTables"]
    table = route_table(tables, host["SubnetId"])
    require(table["OwnerId"] == c["account"] and table["VpcId"] == c["vpc"], "wrong_route_table")
    return dict(caller=who["caller"], cidrs=cidrs, ip=str(ip), subnet=host["SubnetId"],
                table=table["RouteTableId"]), table["Routes"]


def peer(c):
    rows = cloud.aws(c["from"], "ec2", "describe-vpc-peering-connections")["VpcPeeringConnections"]
    matches = []
    for row in rows:
        ends = [row[k] for k in ("RequesterVpcInfo", "AccepterVpcInfo")]
        if {x["VpcId"] for x in ends} != {c[s]["vpc"] for s in SIDES}:
            continue
        if row["Status"]["Code"] in ("deleted", "rejected", "expired", "failed"):
            continue
        for x in ends:
            require(any((x["VpcId"], x["OwnerId"], x["Region"]) ==
                        (c[s]["vpc"], c[s]["account"], c[s]["region"]) for s in SIDES), "wrong_peer")
        matches.append(row)
    require(len(matches) <= 1, "ambiguous_peer")
    return matches[0] if matches else None


def discover(c):
    validate(c)
    src, outbound = endpoint(c["from"])
    dest, inbound = endpoint(c["gateway"])
    require(not any(IPv4Network(x).overlaps(IPv4Network(y)) for x in src["cidrs"] for y in dest["cidrs"]),
            "overlapping_vpcs")
    targets = {"from": src, "gateway": dest}
    row = peer(c)
    link = row["VpcPeeringConnectionId"] if row else None
    routes = {}
    for side, other, entries in (("from", dest, outbound), ("gateway", src, inbound)):
        targets[side]["destination"] = dst = other["ip"] + "/32"
        routes[side] = False
        for entry in entries:
            cidr = entry.get("DestinationCidrBlock")
            if not cidr or cidr == "0.0.0.0/0" or IPv4Address(other["ip"]) not in IPv4Network(cidr):
                continue
            require(cidr == dst and link and entry.get("VpcPeeringConnectionId") == link
                    and entry["State"] == "active", "conflicting_route")
            routes[side] = True
    return targets, row, routes


def plan(name, c):
    targets, row, routes = discover(c)
    require(not row or row["Status"]["Code"] == "active", "existing_peer_not_active")
    guard = command(targets["gateway"]["ip"]) if c.get("ciGuard") else None
    value = dict(name=name, config=c, targets=targets, existing_routes=routes,
                 existing_peer=row["VpcPeeringConnectionId"] if row else None,
                 ci_command=guard, observed=int(time.time()))
    return dict(**value, plan_sha256=sha(encode(value)))


def check(p, intent):
    c = p["config"]
    targets, row, routes = discover(c)
    require(targets == p["targets"], "target_changed")
    expected = p["existing_peer"] or intent.get("peer")
    if expected:
        require(row and row["VpcPeeringConnectionId"] == expected, "peer_changed")
    if row and not p["existing_peer"]:
        require(intent and row["RequesterVpcInfo"]["VpcId"] == c["from"]["vpc"]
                and dict(Key="MillwrightLink", Value=p["plan_sha256"]) in row.get("Tags", []),
                "unapproved_peer")
    require(all(not prior or routes[k] for k, prior in p["existing_routes"].items()), "route_changed")
    return dict(peer=row["VpcPeeringConnectionId"] if row else None,
                state=row["Status"]["Code"] if row else "absent", routes=routes,
                guard_verified_at=intent.get("guard_verified_at"), ci_guard=bool(p["ci_command"]))


def guard(c, code, intent, path):
    invocation = intent.get("command")
    if not invocation:
        result = cloud.aws(c, "ssm", "send-command", "--instance-ids", c["instance"],
                           "--document-name", "AWS-RunShellScript", "--parameters",
                           encode(dict(commands=[code], executionTimeout=["60"])).decode(),
                           "--timeout-seconds", "60", "--comment", "Millwright CI gateway exception")
        intent["command"] = invocation = result["Command"]["CommandId"]
        save(path, intent)
    for _ in range(25):
        r = cloud.aws(c, "ssm", "get-command-invocation", "--command-id", invocation, "--instance-id",
                      c["instance"], absent=b"InvocationDoesNotExist")
        if r and r["Status"] not in ("Pending", "Delayed", "InProgress", "Cancelling"):
            intent.pop("command")
            if r["Status"] == "Success" and r["StandardOutputContent"].strip() == "verified":
                intent["guard_verified_at"] = int(time.time())
                save(path, intent)
                return
            save(path, intent)
            raise Invalid("inspect_runner_guard_before_retry")
        time.sleep(2)
    raise Invalid("ssm_pending_resume_same_plan")


def apply(p, intent, path):
    c, digest = p["config"], p["plan_sha256"]
    status = check(p, intent)
    if intent.get("complete"):
        require(status["state"] == "active" and all(status["routes"].values()), "completed_link_changed")
        return status
    require(intent or 0 <= time.time() - p["observed"] < 86400, "refresh_plan")
    code = command(p["targets"]["gateway"]["ip"]) if c.get("ciGuard") else None
    require(p["ci_command"] == code, "guard_changed")
    if not status["peer"]:
        intent.update(plan_sha256=digest)
        save(path, intent)
        tags = [dict(ResourceType="vpc-peering-connection", Tags=[dict(Key="MillwrightLink", Value=digest)])]
        created = cloud.aws(c["from"], "ec2", "create-vpc-peering-connection", "--vpc-id", c["from"]["vpc"],
                            "--peer-vpc-id", c["gateway"]["vpc"], "--peer-owner-id", c["gateway"]["account"],
                            "--tag-specifications", encode(tags).decode())
        intent["peer"] = created["VpcPeeringConnection"]["VpcPeeringConnectionId"]
        save(path, intent)
    else:
        intent.update(plan_sha256=digest, peer=status["peer"])
        save(path, intent)
    accepted = False
    for _ in range(12):
        row = peer(c)
        if row:
            require(row["VpcPeeringConnectionId"] == intent["peer"], "peer_changed")
            if not p["existing_peer"]:
                require(dict(Key="MillwrightLink", Value=digest) in row.get("Tags", [])
                        and row["RequesterVpcInfo"]["VpcId"] == c["from"]["vpc"], "unapproved_peer")
            if row["Status"]["Code"] == "active":
                break
            if row["Status"]["Code"] == "pending-acceptance" and not accepted and not p["existing_peer"]:
                cloud.identity(c["gateway"])
                cloud.aws(c["gateway"], "ec2", "accept-vpc-peering-connection",
                          "--vpc-peering-connection-id", intent["peer"])
                accepted = True
        time.sleep(2)
    else:
        raise Invalid("peer_pending_resume_same_plan")
    status = check(p, intent)
    require(status["state"] == "active", "peer_not_active")
    for side in reversed(SIDES):
        if not status["routes"][side]:
            t = p["targets"][side]
            result = cloud.aws(c[side], "ec2", "create-route", "--route-table-id", t["table"],
                               "--destination-cidr-block", t["destination"],
                               "--vpc-peering-connection-id", intent["peer"])
            require(result.get("Return") is True, "route_unconfirmed")
    status = check(p, intent)
    require(status["state"] == "active" and all(status["routes"].values()), "route_unconfirmed")
    if code and not intent.get("guard_verified_at"):
        guard(c["from"], code, intent, path)
    intent["complete"] = True
    save(path, intent)
    return dict(status, guard_verified_at=intent.get("guard_verified_at"))


def handle(a):
    require(valid(NAME, a.name), "invalid_name")
    root = directory() / ".gateway-links"
    root.mkdir(mode=0o700, exist_ok=True)
    private(root)
    path = root / a.name
    if a.op == "plan":
        path.mkdir(mode=0o700, exist_ok=True)
    private(path)
    fd = lock(path)
    try:
        pending, proposal = path / "intent.json", path / "plan.json"
        if a.op == "plan":
            require(not pending.exists(), "review_previous_intent")
            value = plan(a.name, read(a.config))
            save(proposal, value)
            return value
        p = read(proposal)
        digest = p.pop("plan_sha256")
        require(digest == sha(encode(p)) and p["name"] == a.name, "plan_changed")
        p["plan_sha256"] = digest
        if a.op == "show":
            return p
        intent = read(pending) if pending.exists() else {}
        require(not intent or intent["plan_sha256"] == digest, "intent_mismatch")
        if a.op == "status":
            return check(p, intent)
        require(a.approve == digest, "approval_mismatch")
        return apply(p, intent, pending)
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(prog="millwright gateway link", description=__doc__)
    subs = parser.add_subparsers(dest="op", required=True)
    for op in ("plan", "show", "apply", "status"):
        sub = subs.add_parser(op, allow_abbrev=False)
        sub.add_argument("name")
        if op == "plan":
            sub.add_argument("--config", type=Path, required=True)
        if op == "apply":
            sub.add_argument("--approve", required=True)
    try:
        print(json.dumps(dict(schema=1, ok=True, result=handle(parser.parse_args())), indent=2))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Invalid) else "link_configuration_or_transport_error"
        print(json.dumps(dict(schema=1, ok=False, reason=reason)))
        sys.exit(2)


if __name__ == "__main__":
    os.umask(0o077)
    main()
