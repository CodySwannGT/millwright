import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import factory  # noqa: E402
import factory_cloud as cloud  # noqa: E402
import factory_update as update  # noqa: E402
from factory_common import Invalid, encode, example, read, save, sha, validate  # noqa: E402

DIGEST = "a" * 64
STACK = "arn:aws:cloudformation:us-east-1:123456789012:stack/millwright-forge/1"


def deployed():
    key = f"millwright/forge/{DIGEST}.tar.gz"
    return {"Resources": {
        "Host": {"Type": "AWS::EC2::Instance", "Properties": {
            "InstanceType": "t3a.medium", "CreditSpecification": {"CPUCredits": "standard"},
            "UserData": {"Fn::Base64": "get " + key + "\nbash ./aws_bootstrap.sh\n"}}},
        "Data": {"Type": "AWS::EC2::Volume", "Properties": {"Size": 100, "Encrypted": True}},
        "Role": {"Type": "AWS::IAM::Policy", "Properties": {"Resource": "arn:aws:s3:::bucket/" + key}}},
        "Outputs": {"InstanceId": {"Value": {"Ref": "Host"}}}}


def rendered(credits):
    """What current stack code makes of the same input: a newer startup script, and the alarm with unlimited."""
    t = deployed()
    t["Resources"]["Host"]["Properties"]["UserData"] = {"Fn::Base64": "a newer startup script"}
    t["Resources"]["Host"]["Properties"]["CreditSpecification"] = {"CPUCredits": credits}
    if credits == "unlimited":
        t["Resources"]["SurplusCredits"] = {"Type": "AWS::CloudWatch::Alarm", "Properties": {
            "MetricName": "CPUSurplusCreditsCharged", "Threshold": 0}}
    return t


def config(**kw):
    """A valid configuration from before cpuCredits existed, as on a host deployed earlier."""
    c = example("aws")
    del c["cpuCredits"]
    c.update({"instanceType": "t3a.medium", **kw})
    return validate(c)


class CloudFormation:
    """Just enough of CloudFormation, with the calls that write recorded in order."""

    def __init__(self, template, listed=None):
        self.template, self.status, self.writes, self.change = template, "CREATE_COMPLETE", [], None
        self.listed = listed
        self.polls = 0

    def __call__(self, c, service, verb, *args, region=None, absent=None):
        a = dict(zip(args[::2], args[1::2]))
        if verb == "get-caller-identity":
            return dict(Account="123456789012", Arn="arn:aws:iam::123456789012:user/operator")
        if verb == "describe-stacks":
            if self.status == "UPDATE_IN_PROGRESS":
                self.polls += 1
                if self.polls > 1:
                    self.status = "UPDATE_COMPLETE"
            return dict(Stacks=[dict(StackId=STACK, StackStatus=self.status,
                                     Tags=[dict(Key="MillwrightPlan", Value="p" * 64)],
                                     Outputs=[dict(OutputKey="InstanceId", OutputValue="i-1"),
                                              dict(OutputKey="VolumeId", OutputValue="vol-1")])])
        if verb == "describe-stack-events":
            return dict(StackEvents=[dict(StackId=STACK, PhysicalResourceId=STACK, EventId="completion",
                                          ResourceType="AWS::CloudFormation::Stack", ResourceStatus=self.status,
                                          ClientRequestToken=self.change["token"])])
        if verb == "list-change-sets":
            rows = [dict(ChangeSetId="cs", ExecutionStatus=self.change["status"])] if self.change else []
            return dict(Summaries=rows)
        if verb == "get-template":
            return dict(TemplateBody=self.change["template"] if "--change-set-name" in a else self.template)
        if verb == "describe-instance-credit-specifications":
            credits = self.template["Resources"]["Host"]["Properties"]["CreditSpecification"]["CPUCredits"]
            return dict(InstanceCreditSpecifications=[dict(InstanceId="i-1", CpuCredits=credits)])
        if verb == "describe-instance-types":
            return dict(InstanceTypes=[dict(VCpuInfo=dict(DefaultVCpus=2))])
        self.writes.append(verb)
        if verb == "create-change-set":
            self.change = dict(template=json.loads(a["--template-body"]), status="AVAILABLE")
            return dict(Id="cs")
        if verb == "describe-change-set":
            self.writes.pop()
            listed = self.listed if self.listed is not None else [
                dict(Type="Resource", ResourceChange=dict(
                    Action="Modify", LogicalResourceId="Host", ResourceType="AWS::EC2::Instance", Replacement="False",
                    Details=[dict(Target=dict(Attribute="Properties", Name="CreditSpecification",
                                              RequiresRecreation="Never"))])),
                dict(Type="Resource", ResourceChange=dict(
                    Action="Add", LogicalResourceId="SurplusCredits", ResourceType="AWS::CloudWatch::Alarm"))]
            return dict(Status="CREATE_COMPLETE", ExecutionStatus=self.change["status"], Changes=listed,
                        ChangeSetId="cs", ChangeSetName=a["--change-set-name"], StackId=STACK)
        if verb == "execute-change-set":
            self.change["token"] = a["--client-request-token"]
            self.change["status"] = "EXECUTE_COMPLETE"
            self.template, self.status = self.change["template"], "UPDATE_IN_PROGRESS"
            return {}
        if verb == "delete-change-set":
            return {}
        raise AssertionError(verb)


class Update(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name, "forge")
        self.path.mkdir()
        self.before = config()
        self.receipt = dict(id=STACK, instance="i-1", volume="vol-1", plan_sha256="p" * 64,
                            config=sha(encode(self.before)))
        save(self.path / "deployment.json", self.receipt)
        save(self.path / "factory.json", self.before)

    def fake(self, aws, credits=None):
        def render(path, component, fields, out="template.json"):
            self.assertEqual((fields["sha256"], fields["key"]), (DIGEST, f"millwright/forge/{DIGEST}.tar.gz"))
            save(path / out, encode(rendered(fields["cpuCredits"])))
            return {}
        return [patch.object(cloud, "aws", aws), patch.object(cloud, "render", render),
                patch.object(cloud, "estimate", return_value=dict(monthly_usd=30, surplus_ceiling_usd=58.4))]

    def run_with(self, patches, fn, *a):
        for p in patches:
            p.start()
        try:
            return fn(*a)
        finally:
            for p in patches:
                p.stop()

    def test_read_back_and_apply_the_update_without_replacing_the_creation_plan(self):
        aws = CloudFormation(deployed())
        save(self.path / "plan.json", {"original": True})
        save(self.path / "changed.json", config(cpuCredits="unlimited"))

        def cli(op, *args):
            with patch.object(sys, "argv", ["factory", op, "forge", *args]), patch.object(update.time, "sleep"):
                return self.run_with(self.fake(aws), factory.operate, factory.parse(), self.path)

        reviewed = cli("plan", "--config", str(self.path / "changed.json"))
        self.assertEqual(cli("show", "--update"), reviewed)
        self.assertEqual(cli("show"), {"original": True})
        self.assertEqual(aws.writes, [])
        self.assertEqual(cli("deploy", "--approve", reviewed["plan_sha256"])["state"], "updated")
        self.assertTrue(cli("deploy", "--approve", reviewed["plan_sha256"])["replayed"])
        self.assertEqual(cli("show", "--update"), reviewed)
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])

    def test_an_absent_default_is_no_change(self):
        self.assertEqual(update.changed_fields(config(), config(cpuCredits="standard")), [])
        self.assertEqual(update.changed_fields(config(), config(cpuCredits="unlimited")), ["cpuCredits"])

    def test_plans_only_the_credit_mode_and_its_alarm_and_keeps_the_startup_script(self):
        aws = CloudFormation(deployed())
        p = self.run_with(self.fake(aws), update.plan, self.path, config(cpuCredits="unlimited"), self.before,
                          self.receipt)
        self.assertEqual(p["changes"], [
            dict(resource="Host", type="AWS::EC2::Instance", action="Modify", properties=["CreditSpecification"]),
            dict(resource="SurplusCredits", type="AWS::CloudWatch::Alarm", action="Add")])
        proposed = read(self.path / "update-template.json")
        self.assertEqual(proposed["Resources"]["Host"]["Properties"]["UserData"],
                         deployed()["Resources"]["Host"]["Properties"]["UserData"])
        self.assertEqual(p["estimate"]["surplus_ceiling_usd"], 58.4)
        self.assertEqual(aws.writes, [])  # Planning asks AWS nothing that changes it.

    def test_refuses_what_would_need_a_new_host_before_asking_aws(self):
        aws = CloudFormation(deployed())
        for c, reason in ((config(instanceType="t3a.large"), "change_needs_new_host"),
                          (config(publicIpv4=True), "change_needs_new_host"),
                          (config(), "no_configuration_change")):
            with self.subTest(reason=reason), self.assertRaisesRegex(Invalid, reason):
                self.run_with(self.fake(aws), update.plan, self.path, c, self.before, self.receipt)
        self.assertEqual(aws.writes, [])

    def test_refuses_template_changes_beyond_the_allowed_ones(self):
        base = deployed()
        moved = copy.deepcopy(base)
        moved["Resources"]["Data"]["Properties"]["Size"] = 200
        self.assertFalse(update.allowed(update.changes(base, moved)))
        typed = copy.deepcopy(base)
        typed["Resources"]["Host"]["Properties"]["InstanceType"] = "t3a.large"
        self.assertFalse(update.allowed(update.changes(base, typed)))
        gone = copy.deepcopy(base)
        del gone["Resources"]["Role"]
        self.assertFalse(update.allowed(update.changes(base, gone)))
        outputs = copy.deepcopy(base)
        outputs["Outputs"]["Extra"] = {"Value": "x"}
        with self.assertRaisesRegex(Invalid, "update_changes_more_than_resources"):
            update.changes(base, outputs)

    def plan(self, aws, c=None):
        c = c or config(cpuCredits="unlimited")
        p = self.run_with(self.fake(aws), update.plan, self.path, c, self.before, self.receipt)
        save(self.path / "update-plan.json", dict(p, proposed=c))
        return p

    def test_applies_the_change_set_cloudformation_confirms_and_the_host_stays(self):
        aws = CloudFormation(deployed())
        p = self.plan(aws)
        with patch.object(update.time, "sleep"):
            result = self.run_with(self.fake(aws), update.apply, self.path, config(cpuCredits="unlimited"), p)
        self.assertEqual(result["state"], "updated")
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])
        self.assertEqual(aws.template["Resources"]["Host"]["Properties"]["CreditSpecification"],
                         {"CPUCredits": "unlimited"})

    def test_a_change_set_that_replaces_or_differs_is_never_run(self):
        replaces = [dict(Type="Resource", ResourceChange=dict(
            Action="Modify", LogicalResourceId="Host", ResourceType="AWS::EC2::Instance", Replacement="True",
            Details=[dict(Target=dict(Attribute="Properties", Name="CreditSpecification", RequiresRecreation="Always"))]))]
        more = [dict(Type="Resource", ResourceChange=dict(
            Action="Modify", LogicalResourceId="Host", ResourceType="AWS::EC2::Instance", Replacement="False",
            Details=[dict(Target=dict(Attribute="Properties", Name=n, RequiresRecreation="Never"))
                     for n in ("CreditSpecification", "UserData")]))]
        for listed, reason in ((replaces, "change_set_replaces"), (more, "change_set_differs_from_plan")):
            with self.subTest(reason=reason):
                aws = CloudFormation(deployed(), listed=listed)
                (self.path / "update-intent.json").unlink(missing_ok=True)
                p = self.plan(aws)
                with patch.object(update.time, "sleep"), self.assertRaisesRegex(Invalid, reason):
                    self.run_with(self.fake(aws), update.apply, self.path, config(cpuCredits="unlimited"), p)
                self.assertNotIn("execute-change-set", aws.writes)

    def test_a_stack_changed_since_the_plan_is_left_alone(self):
        aws = CloudFormation(deployed())
        p = self.plan(aws)
        aws.template = rendered("standard")
        with self.assertRaisesRegex(Invalid, "stack_template_changed"):
            self.run_with(self.fake(aws), update.apply, self.path, config(cpuCredits="unlimited"), p)
        self.assertEqual(aws.writes, [])

    def test_the_cli_moves_the_configuration_only_after_the_host_matches_and_replays_after(self):
        aws = CloudFormation(deployed())
        p = self.plan(aws)
        with patch.object(update.time, "sleep"):
            result = self.run_with(self.fake(aws), factory.update, self.path, self.before, p["plan_sha256"])
        self.assertEqual(result["state"], "updated")
        receipt = read(self.path / "deployment.json")
        self.assertEqual(receipt["config"], p["config"])
        self.assertEqual(receipt["updates"][0]["fields"], ["cpuCredits"])
        self.assertEqual(receipt["plan_sha256"], "p" * 64)  # The stack keeps the plan that created it.
        self.assertEqual(read(self.path / "factory.json")["cpuCredits"], "unlimited")
        self.assertFalse((self.path / "update-intent.json").exists())
        again = self.run_with(self.fake(aws), factory.update, self.path, read(self.path / "factory.json"),
                              p["plan_sha256"])
        self.assertTrue(again["replayed"])
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])

    def commit(self, provider, p):
        current = read(self.path / "factory.json")
        with patch.object(update.time, "sleep"):
            return self.run_with(self.fake(provider), factory.update, self.path, current, p["plan_sha256"])

    def test_an_old_success_never_advances_the_receipt_or_repeats_an_uncertain_execute(self):
        aws = CloudFormation(deployed())
        aws.status = "UPDATE_COMPLETE"
        p = self.plan(aws)

        def delayed(c, service, verb, *args, **kw):
            if verb == "execute-change-set":
                aws.writes.append(verb)
                return {}  # Neither stack nor change set reads have caught up.
            return aws(c, service, verb, *args, **kw)

        for _ in range(2):
            with self.assertRaisesRegex(Invalid, "execution_unconfirmed_inspect_change_set"):
                self.commit(delayed, p)
            self.assertEqual(read(self.path / "deployment.json"), self.receipt)
            self.assertEqual(read(self.path / "factory.json"), self.before)
        aws.template = aws.change["template"]
        aws.change["token"] = update.change_name(p)
        self.assertEqual(self.commit(aws, p)["state"], "updated")
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])

    def test_another_change_set_cannot_be_discarded_by_execution(self):
        aws = CloudFormation(deployed())
        p = self.plan(aws)
        sibling = dict(ChangeSetId="another", ExecutionStatus="AVAILABLE")
        hidden = False

        def competing(c, service, verb, *args, **kw):
            data = aws(c, service, verb, *args, **kw)
            if verb == "list-change-sets" and aws.change:
                if hidden:
                    data["NextToken"] = "more"
                else:
                    data["Summaries"].append(sibling)
            return data

        with self.assertRaisesRegex(Invalid, "inspect_other_change_sets"):
            self.commit(competing, p)
        hidden = True
        with self.assertRaisesRegex(Invalid, "change_set_list_incomplete"):
            self.commit(competing, p)
        self.assertEqual(aws.writes, ["create-change-set"])
        self.assertEqual(read(self.path / "deployment.json"), self.receipt)
        self.assertEqual(self.commit(aws, p)["state"], "updated")
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])

    def test_existing_proposals_are_left_for_their_owners(self):
        aws = CloudFormation(deployed())

        def pending(c, service, verb, *args, **kw):
            if verb == "list-change-sets":
                return dict(Summaries=[dict(ChangeSetId="other", ExecutionStatus="UNAVAILABLE")])
            return aws(c, service, verb, *args, **kw)

        with self.assertRaisesRegex(Invalid, "inspect_other_change_sets"):
            self.plan(pending)
        self.assertFalse((self.path / "update-plan.json").exists())
        self.assertEqual(aws.writes, [])

    def test_the_credit_mode_and_the_latest_stack_event_must_match(self):
        aws = CloudFormation(deployed())
        p = self.plan(aws)
        stale = "event"

        def lagged(c, service, verb, *args, **kw):
            result = aws(c, service, verb, *args, **kw)
            if verb == "describe-stack-events" and stale == "event":
                recent = dict(result["StackEvents"][0], ClientRequestToken="another-operation")
                result["StackEvents"].insert(0, recent)
            if verb == "describe-instance-credit-specifications" and stale == "mode":
                result["InstanceCreditSpecifications"][0]["CpuCredits"] = "standard"
            return result

        for stale in ("event", "mode"):
            with self.subTest(stale=stale), self.assertRaisesRegex(Invalid, "stack_update_pending"):
                self.commit(lagged, p)
            self.assertEqual(read(self.path / "deployment.json"), self.receipt)
        result = self.commit(aws, p)
        self.assertEqual(result["confirmed"], dict(change_set="cs", event="completion",
                                                    cpuCredits="unlimited", template_sha256=p["template_sha256"]))
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])

    def recover_write(self, filename):
        aws = CloudFormation(deployed())
        p = self.plan(aws)

        def interrupted(path, data):
            save(path, data)
            if path.name == filename:
                raise OSError("interrupted")

        with patch.object(factory, "save", interrupted), self.assertRaises(OSError):
            self.commit(aws, p)
        self.assertTrue((self.path / "update-intent.json").exists())
        with self.assertRaisesRegex(Invalid, "reconcile_prior_update"):
            self.plan(aws)
        recorded = read(self.path / "deployment.json")
        self.assertEqual(len(recorded["updates"]), 1)
        self.assertTrue(self.commit(aws, p)["replayed"])
        self.assertEqual(read(self.path / "deployment.json"), recorded)
        self.assertEqual(read(self.path / "factory.json")["cpuCredits"], "unlimited")
        self.assertFalse((self.path / "update-intent.json").exists())
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])

    def test_resume_after_the_receipt_was_saved(self):
        self.recover_write("deployment.json")

    def test_resume_after_the_configuration_was_saved(self):
        self.recover_write("factory.json")

    def test_resume_after_create_rechecks_the_proposal_and_the_live_template(self):
        aws = CloudFormation(deployed())
        p = self.plan(aws)

        def lost(c, service, verb, *args, **kw):
            result = aws(c, service, verb, *args, **kw)
            if verb == "create-change-set":
                raise Invalid("lost_reply")
            return result

        with self.assertRaisesRegex(Invalid, "lost_reply"):
            self.commit(lost, p)
        original = read(self.path / "update-plan.json")
        changed = dict(original, proposed=dict(original["proposed"], slots=3))
        save(self.path / "update-plan.json", changed)
        with self.assertRaisesRegex(Invalid, "plan_changed"):
            self.commit(aws, p)
        save(self.path / "update-plan.json", original)
        aws.template = rendered("standard")
        with self.assertRaisesRegex(Invalid, "stack_changed"):
            self.commit(aws, p)
        self.assertEqual(aws.writes, ["create-change-set"])
        aws.template = deployed()
        self.assertEqual(self.commit(aws, p)["state"], "updated")
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])

    def test_the_approved_change_set_requires_the_exact_template(self):
        aws = CloudFormation(deployed())
        p = self.plan(aws)

        def changed(c, service, verb, *args, **kw):
            data = aws(c, service, verb, *args, **kw)
            if verb == "get-template" and "--change-set-name" in args:
                data["TemplateBody"] = rendered("unlimited")
            return data

        with self.assertRaisesRegex(Invalid, "change_set_template_changed"):
            self.commit(changed, p)
        self.assertEqual(aws.writes, ["create-change-set"])
        self.assertEqual(read(self.path / "deployment.json"), self.receipt)

    def test_an_interrupted_update_resumes_without_a_second_change_set(self):
        aws = CloudFormation(deployed())
        p = self.plan(aws)
        real = aws.__call__

        def cut(c, service, verb, *a, **kw):
            if verb == "execute-change-set":
                real(c, service, verb, *a, **kw)
                raise Invalid("aws_cli_missing_or_timeout")  # The answer is lost after the change set ran.
            return real(c, service, verb, *a, **kw)
        with patch.object(update.time, "sleep"), self.assertRaises(Invalid):
            self.run_with(self.fake(cut), factory.update, self.path, self.before, p["plan_sha256"])
        self.assertTrue((self.path / "update-intent.json").exists())
        self.assertEqual(read(self.path / "deployment.json")["config"], self.receipt["config"])
        with patch.object(update.time, "sleep"):
            result = self.run_with(self.fake(aws), factory.update, self.path, self.before, p["plan_sha256"])
        self.assertEqual(result["state"], "updated")
        self.assertEqual(aws.writes, ["create-change-set", "execute-change-set"])


if __name__ == "__main__":
    unittest.main()
