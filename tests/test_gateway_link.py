"""Local API transcript and guard file exercises. Never invoke AWS or the host firewall."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
sys.path.insert(0, str(ROOT / "scripts"))
import gateway_link as link


def target(n):
    return dict(account=str(n)*12, region="us-east-1", profile=f"operator-{n}",
                instance="i-" + str(n)*17, vpc="vpc-" + str(n)*17)


class Links(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = Path(td.name)
        self.enterContext(patch.dict(os.environ, MW_OPERATOR_HOME=str(self.path / "registry")))
        self.config = {"source": "ci", "from": target(1), "gateway": target(2), "ciGuard": True}
        self.input = self.path / "cfg"
        self.enterContext(patch.object(link.cloud, "aws", self.api))
        self.enterContext(patch.object(link.time, "sleep", lambda _: None))
        self.peers = []
        self.routes = {1: [], 2: []}
        self.writes = []
        self.ip = {1: "10.20.1.3", 2: "10.30.1.8"}
        self.fault = None

    def cli(self, op, approve=None):
        self.input.write_text(json.dumps(self.config))
        return link.handle(argparse.Namespace(op=op, name="test", config=self.input, approve=approve))

    def api(self, c, service, op, *args, **opts):
        n = int(c["account"][0])
        row = target(n)
        address = self.ip[n]
        arg = lambda flag: args[args.index("--" + flag) + 1]
        if op == "get-caller-identity":
            return dict(Account=row["account"], Arn="arn:example:operator-" + str(n))
        if op == "describe-instances":
            host = dict(InstanceId=row["instance"], VpcId=row["vpc"], SubnetId="subnet-" + str(n),
                        State=dict(Name="running"), PrivateIpAddress=address)
            return dict(Reservations=[dict(OwnerId=row["account"], Instances=[host])])
        if op == "describe-vpcs":
            networks = [dict(CidrBlock=address.rsplit(".", 2)[0]+".0.0/16", CidrBlockState=dict(State="associated"))]
            return dict(Vpcs=[dict(OwnerId=row["account"], VpcId=row["vpc"], State="available",
                                   CidrBlockAssociationSet=networks)])
        if op == "describe-route-tables":
            def table(main):
                assoc = dict(Main=main, AssociationState=dict(State="associated"))
                if not main:
                    assoc["SubnetId"] = "subnet-" + str(n)
                return dict(OwnerId=row["account"], VpcId=row["vpc"], Associations=[assoc],
                            RouteTableId=("main-" if main else "sub-")+str(n), Routes=self.routes[n])
            return dict(RouteTables=[table(True), table(False)] if n == 1 else [table(True)])
        if op == "describe-vpc-peering-connections":
            return dict(VpcPeeringConnections=self.peers)
        self.writes.append((n, op))
        if op == "create-vpc-peering-connection":
            self.assertFalse(self.peers)
            self.assertEqual(arg("peer-owner-id"), target(2)["account"])

            def end(i):
                return dict(OwnerId=target(i)["account"], VpcId=target(i)["vpc"], Region=c["region"])

            self.peers.append(dict(VpcPeeringConnectionId="pcx-test", RequesterVpcInfo=end(1),
                                   AccepterVpcInfo=end(2), Status=dict(Code="pending-acceptance"),
                                   Tags=json.loads(arg("tag-specifications"))[0]["Tags"]))
            result = dict(VpcPeeringConnection=self.peers[0])
        elif op == "accept-vpc-peering-connection":
            self.assertEqual(n, 2)
            self.peers[0]["Status"]["Code"] = "active"
            result = {}
        elif op == "create-route":
            self.assertEqual(arg("vpc-peering-connection-id"), "pcx-test")
            self.assertEqual(arg("route-table-id"), "sub-1" if n == 1 else "main-2")
            self.assertEqual(arg("destination-cidr-block"), self.ip[3-n] + "/32")
            self.assertFalse(self.routes[n])
            self.routes[n].append(dict(DestinationCidrBlock=arg("destination-cidr-block"),
                                       State="active", VpcPeeringConnectionId="pcx-test"))
            result = dict(Return=True)
        elif op == "send-command":
            self.assertEqual((n, arg("instance-ids")), (1, target(1)["instance"]))
            self.assertEqual(json.loads(arg("parameters"))["commands"], [link.command(self.ip[2])])
            result = dict(Command=dict(CommandId="one"))
        elif op == "get-command-invocation":
            self.assertEqual(arg("command-id"), "one")
            result = dict(Status="Success", StandardOutputContent="verified\n")
        else:
            raise AssertionError(op)
        if self.fault == op:
            self.fault = None
            raise link.Invalid("lost_response")
        return result

    def test_interrupted_peer_and_route_resume_with_shared_peer(self):
        p = self.cli("plan")
        self.assertEqual(self.cli("show"), p)
        self.assertEqual(self.cli("status")["state"], "absent")
        with self.assertRaisesRegex(link.Invalid, "approval_mismatch"):
            self.cli("apply", "0"*64)
        self.assertEqual(self.writes, [])
        for op in ("create-vpc-peering-connection", "create-route", "get-command-invocation"):
            self.fault = op
            with self.assertRaisesRegex(link.Invalid, "lost_response"):
                self.cli("apply", p["plan_sha256"])
        status = self.cli("apply", p["plan_sha256"])
        self.assertTrue(status["guard_verified_at"])
        self.assertEqual(status["routes"], {"from": True, "gateway": True})
        self.assertEqual(self.cli("apply", p["plan_sha256"]), status)
        self.assertEqual(self.cli("status"), status)
        self.assertEqual(link.plan("another", self.config)["existing_peer"], "pcx-test")
        self.assertEqual(self.writes, [(1, "create-vpc-peering-connection"), (2, "accept-vpc-peering-connection"),
                                      (2, "create-route"), (1, "create-route"), (1, "send-command"),
                                      (1, "get-command-invocation"), (1, "get-command-invocation")])

    def test_factory_does_not_change_firewall(self):
        self.config.update(source="factory")
        with self.assertRaisesRegex(link.Invalid, "invalid_gateway_link"):
            self.cli("plan")
        del self.config["ciGuard"]
        p = self.cli("plan")
        self.assertIsNone(p["ci_command"])
        self.assertEqual(self.cli("apply", p["plan_sha256"])["state"], "active")
        self.assertNotIn((1, "send-command"), self.writes)

    def test_scope_overlap_drift_and_conflicts(self):
        p = self.cli("plan")
        self.ip[2] = "10.20.2.3"
        with self.assertRaisesRegex(link.Invalid, "overlapping"):
            self.cli("apply", p["plan_sha256"])
        self.ip[2] = "10.30.2.3"
        with self.assertRaisesRegex(link.Invalid, "target_changed"):
            self.cli("apply", p["plan_sha256"])
        self.routes[2] = [dict(DestinationCidrBlock="10.20.1.3/32", GatewayId="other")]
        with self.assertRaisesRegex(link.Invalid, "conflicting_route"):
            self.cli("plan")
        self.config["gateway"]["region"] = "us-west-1"
        with self.assertRaisesRegex(link.Invalid, "same_region"):
            self.cli("plan")
        self.assertEqual(self.writes, [])

    def test_dont_accept_unrelated_pending_peer(self):
        digest = self.cli("plan")["plan_sha256"]
        self.fault = "create-vpc-peering-connection"
        with self.assertRaisesRegex(link.Invalid, "lost_response"):
            self.cli("apply", digest)
        self.peers[0]["Tags"] = []
        with self.assertRaisesRegex(link.Invalid, "unapproved_peer"):
            self.cli("apply", digest)
        self.assertEqual(len(self.writes), 1)

    def test_guard_persist_and_insert_only(self):
        base = (ROOT / "scripts/ushr_bootstrap.sh").read_text().split("<<'NFT'\n", 1)[1].split("\nNFT", 1)[0] + "\n"
        guard = self.path / "guard.nft"
        guard.write_text(base)
        inserted = []
        rule = 'iifname "ushr-jobs" ip daddr 10.30.1.8 tcp dport 8443 accept'
        entry = next(line.strip() for line in base.splitlines() if "10.0.0.0" in line)

        def run(args, input=None, **kwargs):
            out = ""
            if args[:3] == ("systemctl", "is-active", "--quiet"):
                self.assertEqual(args[3], "ushr-guard.service")
            elif args[:3] == ("nft", "-c", "-f"):
                self.assertEqual(Path(args[3]).read_text().replace("    "+rule+"\n", ""), base)
            elif args == ("nft", "-f", "-"):
                self.assertEqual(input, "insert rule inet ushr forward position 25 "+rule+"\n")
                inserted.append(rule + " # handle 26\n")
            elif args[:4] == ("nft", "-n", "-a", "list"):
                out = base if args[4] == "table" else "".join(inserted) + entry + " # handle 25\n"
            else:
                raise AssertionError(args)
            return subprocess.CompletedProcess(args, 0, stdout=out)

        with patch.object(subprocess, "run", run), patch("builtins.print"):
            link.ci_rule(self.ip[2], guard)
            link.ci_rule(self.ip[2], guard)
            self.assertEqual(len(inserted), 1)
            self.assertEqual(guard.read_text().replace("    "+rule+"\n", ""), base)
            guard.write_text("custom\n")
            with self.assertRaises(SystemExit):
                link.ci_rule(self.ip[2], guard)
        proc = subprocess.run(["bash", "-n"], input=link.command(self.ip[2]), text=True)
        self.assertEqual(proc.returncode, 0)
