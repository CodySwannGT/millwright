"""Change a deployed AWS factory host in place through one reviewed CloudFormation change set.

Only changes that keep the host, its data and its address running are offered: today the CPU credit mode, and the alarm
that comes with unlimited credits. The startup script stays as deployed, because it only runs on the first boot and a
change to it would stop and start the host. Anything else needs a new host and is refused before AWS is asked."""

import json
import re
import time

import factory_cloud as cloud
from factory_common import Invalid, encode, read, require, save, sha

UPDATABLE = ("cpuCredits",)
# What each kind of difference may touch. Anything outside this list is refused.
ALLOWED = {("Modify", "Host", "AWS::EC2::Instance"): {"CreditSpecification"},
           ("Add", "SurplusCredits", "AWS::CloudWatch::Alarm"): None,
           ("Remove", "SurplusCredits", "AWS::CloudWatch::Alarm"): None}


def changed_fields(old, new):
    keys = set(old) | set(new)
    # An absent field means its default, so writing the default out is no change.
    defaults = dict(cpuCredits="standard", publicIpv4=False)
    return sorted(k for k in keys if old.get(k, defaults.get(k)) != new.get(k, defaults.get(k)))


def live_template(c, stack_id, change_set=None):
    extra = ("--change-set-name", change_set) if change_set else ()
    body = cloud.aws(c, "cloudformation", "get-template", "--stack-name", stack_id,
                     "--template-stage", "Original", *extra)["TemplateBody"]
    return json.loads(body) if isinstance(body, str) else body


def credit_mode(c, instance):
    items = cloud.aws(c, "ec2", "describe-instance-credit-specifications",
                      "--instance-ids", instance)["InstanceCreditSpecifications"]
    require(len(items) == 1 and items[0].get("InstanceId") == instance and
            items[0].get("CpuCredits") in ("standard", "unlimited"), "credit_mode_unknown")
    return items[0]["CpuCredits"]


def host(row, receipt):
    require(row and cloud.owned(row, receipt["plan_sha256"]) == receipt["id"], "stack_changed")
    outputs = {k["OutputKey"]: k["OutputValue"] for k in row.get("Outputs", [])}
    require(outputs.get("InstanceId") == receipt["instance"] and receipt.get("volume") and
            outputs.get("VolumeId") == receipt["volume"], "host_changed")


def changes(old, new):
    """Each resource that the new template adds, removes or modifies, with the top-level keys or properties it changes."""
    require({k: v for k, v in old.items() if k != "Resources"} == {k: v for k, v in new.items() if k != "Resources"},
            "update_changes_more_than_resources")
    rows, a, b = [], old["Resources"], new["Resources"]
    for key in sorted(set(a) | set(b)):
        if key not in b:
            rows.append(dict(resource=key, type=a[key]["Type"], action="Remove"))
        elif key not in a:
            rows.append(dict(resource=key, type=b[key]["Type"], action="Add"))
        elif a[key] != b[key]:
            pa, pb = a[key].get("Properties", {}), b[key].get("Properties", {})
            touched = sorted(p for p in set(pa) | set(pb) if pa.get(p) != pb.get(p))
            touched += sorted("@" + k for k in (set(a[key]) | set(b[key])) - {"Properties"}
                              if a[key].get(k) != b[key].get(k))
            rows.append(dict(resource=key, type=b[key]["Type"], action="Modify", properties=touched))
    return rows


def allowed(rows):
    for row in rows:
        rule = (row["action"], row["resource"], row["type"])
        if rule not in ALLOWED or (ALLOWED[rule] is not None and not set(row["properties"]) <= ALLOWED[rule]):
            return False
    return True


def exclusive(c, stack, expected=None):
    """Execution retires the stack's other change sets. Leave other pending proposals alone."""
    listing = cloud.aws(c, "cloudformation", "list-change-sets", "--stack-name", stack)
    rows = listing.get("Summaries")
    require(isinstance(rows, list) and not listing.get("NextToken"), "change_set_list_incomplete")
    active = []
    for row in rows:
        if row.get("Status") == "DELETE_COMPLETE" or row.get("ExecutionStatus") == "EXECUTE_COMPLETE":
            continue
        active.append(row.get("ChangeSetId"))
    require(active == ([expected] if expected else []), "inspect_other_change_sets")


def proposal(path, c, before, receipt):
    """Render the template for the changed configuration, keeping the deployed package and startup script."""
    require(c["provider"] == "aws" and receipt.get("id") and receipt.get("instance"), "aws_deployment_required")
    require(receipt["config"] == sha(encode(before)), "deployment_config_changed")
    fields = changed_fields(before, c)
    require(fields, "no_configuration_change")
    require(set(fields) <= set(UPDATABLE), "change_needs_new_host")
    cloud.identity(c)
    row = cloud.stack(c, receipt["id"])
    host(row, receipt)
    require(row["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE"), "stack_not_ready")
    exclusive(c, receipt["id"])
    deployed = live_template(c, receipt["id"])
    found = re.findall(r"millwright/" + re.escape(path.name) + r"/([a-f0-9]{64})\.tar\.gz", json.dumps(deployed))
    require(found and len(set(found)) == 1, "deployed_package_unknown")
    digest = found[0]
    keep = {k: c[k] for k in ("account", "region", "vpc", "subnet", "az", "ami", "instanceType",
                              "storageGiB", "bucket", "tailscaleParameter", "sshKey")}
    keep.update(publicIpv4=c.get("publicIpv4", False), cpuCredits=c.get("cpuCredits", "standard"), name=path.name,
                sha256=digest, key=f"millwright/{path.name}/{digest}.tar.gz")
    cloud.render(path, "stack", keep, out="update-template.json")
    template = read(path / "update-template.json")
    target = template["Resources"].get("Host", {}).get("Properties", {})
    was = deployed["Resources"].get("Host", {}).get("Properties", {})
    require("UserData" in target and "UserData" in was, "deployed_host_unknown")
    target["UserData"] = was["UserData"]  # It ran once at the first boot. A change would stop and start the host.
    save(path / "update-template.json", encode(template))
    rows = changes(deployed, template)
    require(rows, "no_template_change")
    require(allowed(rows), "update_not_supported")
    info, = cloud.aws(c, "ec2", "describe-instance-types", "--instance-types", c["instanceType"])["InstanceTypes"]
    return dict(kind="update", name=path.name, provider="aws", stack=receipt["id"], instance=receipt["instance"],
                volume=receipt["volume"], prior_updates=len(receipt.get("updates", [])),
                observed_credits=credit_mode(c, receipt["instance"]),
                previous_config=receipt["config"], config=sha(encode(c)), fields=fields, changes=rows,
                deployed_template_sha256=sha(encode(deployed)), template_sha256=sha(encode(template)),
                review=str(path / "update-template.json"), deployable=True,
                estimate=cloud.estimate(c, info["VCpuInfo"]["DefaultVCpus"]),
                effect="Updates the stack in place through one change set. The host keeps running, with the same "
                       "instance, data volume and startup script. Nothing is replaced.",
                permissions=["Read stack, events, templates and EC2 credit mode, list change sets, create, read and run one change set"])


def plan(path, c, before, receipt):
    require(not (path / "update-intent.json").exists(), "reconcile_prior_update")
    p = proposal(path, c, before, receipt)
    return dict(p, plan_sha256=sha(encode(p)))


def check_plan(c, p, receipt, approval):
    body = {k: v for k, v in p.items() if k != "plan_sha256"}
    require(approval == p["plan_sha256"] == sha(encode(body)) and p["config"] == sha(encode(c)), "plan_changed")
    require((p["stack"], p["instance"], p["volume"]) == (receipt["id"], receipt["instance"], receipt["volume"]),
            "host_changed")


def matches(listed, approved):
    """Whether CloudFormation's own change set is exactly the approved one, and replaces nothing."""
    got = []
    for change in listed:
        r = change.get("ResourceChange") or {}
        replacement = r.get("Replacement", None if r.get("Action") == "Modify" else "False")
        require(change.get("Type") == "Resource" and replacement == "False", "change_set_replaces")
        props = sorted(d["Target"]["Name"] for d in r.get("Details", []) if d["Target"].get("Attribute") == "Properties")
        if any(d["Target"].get("Attribute") != "Properties" or d["Target"].get("RequiresRecreation") != "Never"
               for d in r.get("Details", [])):
            return False
        got.append((r.get("Action"), r.get("LogicalResourceId"), r.get("ResourceType"),
                    tuple(props) if r.get("Action") == "Modify" else None))
    want = [(a["action"], a["resource"], a["type"],
             tuple(sorted(p for p in a["properties"] if not p.startswith("@"))) if a["action"] == "Modify" else None)
            for a in approved]
    return sorted(got, key=str) == sorted(want, key=str)


def change_name(p):
    return "mw-" + p["plan_sha256"][:40]


def apply(path, c, p, wait=20, tries=180):
    """Create, check and run the approved change set once. Resume with the same plan after any interruption."""
    receipt = read(path / "deployment.json")
    check_plan(c, p, receipt, p["plan_sha256"])
    require(receipt["config"] == p["previous_config"] and
            len(receipt.get("updates", [])) == p["prior_updates"], "plan_changed")
    intent = path / "update-intent.json"
    prior = read(intent) if intent.exists() else None
    name = change_name(p)
    require(prior is None or (prior["plan_sha256"], prior["change_set"]) == (p["plan_sha256"], name),
            "reconcile_prior_update")
    cloud.identity(c)
    if prior and prior.get("executing"):
        return confirm(c, p, receipt, prior["executing"], wait, tries, resumed=True)
    if prior is None:
        row = cloud.stack(c, p["stack"])
        host(row, receipt)
        require(row["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE"), "stack_not_ready")
        require(sha(encode(live_template(c, p["stack"]))) == p["deployed_template_sha256"], "stack_template_changed")
        template = (path / "update-template.json").read_bytes()
        require(sha(template) == p["template_sha256"], "plan_changed")
        exclusive(c, p["stack"])
        prior = dict(plan_sha256=p["plan_sha256"], change_set=name)
        save(intent, prior)
        cloud.aws(c, "cloudformation", "create-change-set", "--stack-name", p["stack"], "--change-set-name", name,
                  "--change-set-type", "UPDATE", "--template-body", template.decode(),
                  "--capabilities", "CAPABILITY_IAM", "--client-token", name)
    for _ in range(tries):
        cs = cloud.aws(c, "cloudformation", "describe-change-set", "--stack-name", p["stack"],
                       "--change-set-name", name)
        if cs["Status"] == "CREATE_COMPLETE" or cs["ExecutionStatus"] != "UNAVAILABLE":
            break
        require(cs["Status"] in ("CREATE_PENDING", "CREATE_IN_PROGRESS"), "change_set_failed")
        time.sleep(wait)
    else:
        raise Invalid("change_set_pending_resume_same_plan")
    require(cs["ExecutionStatus"] == "AVAILABLE" and cs["Status"] == "CREATE_COMPLETE", "change_set_not_ready")
    change_id = cs.get("ChangeSetId")
    require(change_id and cs.get("StackId") == p["stack"] and cs.get("ChangeSetName") == name and
            not cs.get("NextToken"), "change_set_unknown")
    require(matches(cs.get("Changes", []), p["changes"]), "change_set_differs_from_plan")
    require(sha(encode(live_template(c, p["stack"], change_id))) == p["template_sha256"],
            "change_set_template_changed")
    row = cloud.stack(c, p["stack"])
    host(row, receipt)
    require(row["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE") and
            sha(encode(live_template(c, p["stack"]))) == p["deployed_template_sha256"] and
            credit_mode(c, p["instance"]) == p["observed_credits"], "stack_changed")
    exclusive(c, p["stack"], change_id)
    # A lost reply or a stale AVAILABLE must never issue a second execute.
    save(intent, dict(prior, executing=change_id))
    cloud.aws(c, "cloudformation", "execute-change-set", "--stack-name", p["stack"], "--change-set-name", change_id,
              "--client-request-token", name)
    return confirm(c, p, receipt, change_id, wait, tries)


def completion(c, p):
    """The latest stack event must be the completion of this particular execution."""
    events = cloud.aws(c, "cloudformation", "describe-stack-events", "--stack-name", p["stack"],
                       "--max-items", "50")["StackEvents"]
    for event in events:
        if (event["StackId"] == p["stack"] and event.get("PhysicalResourceId") == p["stack"] and
                event["ResourceType"] == "AWS::CloudFormation::Stack"):
            if event["ResourceStatus"] == "UPDATE_COMPLETE" and event.get("ClientRequestToken") == change_name(p):
                return event["EventId"]
            break
    return None


def execution_status(c, stack, change_id):
    """AVAILABLE can be stale. It does not establish either failure or permission to resend."""
    status = cloud.aws(c, "cloudformation", "describe-change-set", "--stack-name", stack,
                       "--change-set-name", change_id)
    require(status.get("ChangeSetId") == change_id and status.get("StackId") == stack, "change_set_unknown")
    require(status["ExecutionStatus"] != "AVAILABLE", "execution_unconfirmed_inspect_change_set")
    require(status["ExecutionStatus"] in ("EXECUTE_IN_PROGRESS", "EXECUTE_COMPLETE"),
            "inspect_cloudformation_events_before_retry")


def confirm(c, p, receipt, change_id, wait, tries, *, resumed=False):
    """A previous stack operation can also report UPDATE_COMPLETE. Read the actual intended result."""
    for attempt in range(tries):
        row = cloud.stack(c, p["stack"])
        require(row and cloud.owned(row, receipt["plan_sha256"]) == p["stack"], "stack_changed")
        status = row["StackStatus"]
        if status == "UPDATE_COMPLETE":
            host(row, receipt)
            digest = sha(encode(live_template(c, p["stack"])))
            require(digest in (p["deployed_template_sha256"], p["template_sha256"]), "stack_template_changed")
            if digest == p["template_sha256"] and row.get("ChangeSetId", change_id) == change_id:
                event = completion(c, p)
                mode = credit_mode(c, p["instance"])
                if event and mode == c.get("cpuCredits", "standard"):
                    proof = dict(change_set=change_id, event=event, template_sha256=digest, cpuCredits=mode)
                    return dict(state="updated", stack=p["stack"], instance=p["instance"], fields=p["fields"],
                                confirmed=proof)
        else:
            require(status in ("CREATE_COMPLETE", "UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS"),
                    "inspect_cloudformation_events_before_retry")
        if status in ("CREATE_COMPLETE", "UPDATE_COMPLETE") and attempt == (0 if resumed else 2):
            execution_status(c, p["stack"], change_id)
        time.sleep(wait)
    raise Invalid("stack_update_pending_resume_same_plan")
