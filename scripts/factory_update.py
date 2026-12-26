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


def live_template(c, stack_id):
    body = cloud.aws(c, "cloudformation", "get-template", "--stack-name", stack_id,
                     "--template-stage", "Original")["TemplateBody"]
    return json.loads(body) if isinstance(body, str) else body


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


def proposal(path, c, before, receipt):
    """Render the template for the changed configuration, keeping the deployed package and startup script."""
    require(c["provider"] == "aws" and receipt.get("id") and receipt.get("instance"), "aws_deployment_required")
    require(receipt["config"] == sha(encode(before)), "deployment_config_changed")
    fields = changed_fields(before, c)
    require(fields, "no_configuration_change")
    require(set(fields) <= set(UPDATABLE), "change_needs_new_host")
    cloud.identity(c)
    row = cloud.stack(c, receipt["id"])
    require(row and cloud.owned(row, receipt["plan_sha256"]) == receipt["id"]
            and row["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE"), "stack_not_ready")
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
    host = template["Resources"].get("Host", {}).get("Properties", {})
    was = deployed["Resources"].get("Host", {}).get("Properties", {})
    require("UserData" in host and "UserData" in was, "deployed_host_unknown")
    host["UserData"] = was["UserData"]  # It ran once at the first boot. A change would stop and start the host.
    save(path / "update-template.json", encode(template))
    rows = changes(deployed, template)
    require(rows, "no_template_change")
    require(allowed(rows), "update_not_supported")
    info, = cloud.aws(c, "ec2", "describe-instance-types", "--instance-types", c["instanceType"])["InstanceTypes"]
    return dict(kind="update", name=path.name, provider="aws", stack=receipt["id"], instance=receipt["instance"],
                previous_config=receipt["config"], config=sha(encode(c)), fields=fields, changes=rows,
                deployed_template_sha256=sha(encode(deployed)), template_sha256=sha(encode(template)),
                review=str(path / "update-template.json"), deployable=True,
                estimate=cloud.estimate(c, info["VCpuInfo"]["DefaultVCpus"]),
                effect="Updates the stack in place through one change set. The host keeps running, with the same "
                       "instance, data volume and startup script. Nothing is replaced.",
                permissions=["Read the stack and its template, create, read and run one change set"])


def plan(path, c, before, receipt):
    p = proposal(path, c, before, receipt)
    return dict(p, plan_sha256=sha(encode(p)))


def matches(listed, approved):
    """Whether CloudFormation's own change set is exactly the approved one, and replaces nothing."""
    got = []
    for change in listed:
        r = change.get("ResourceChange") or {}
        require(change.get("Type") == "Resource" and r.get("Replacement", "False") == "False", "change_set_replaces")
        props = sorted(d["Target"]["Name"] for d in r.get("Details", []) if d["Target"].get("Attribute") == "Properties")
        if any(d["Target"].get("Attribute") != "Properties" or d["Target"].get("RequiresRecreation", "Never") != "Never"
               for d in r.get("Details", [])):
            return False
        got.append((r.get("Action"), r.get("LogicalResourceId"), r.get("ResourceType"),
                    tuple(props) if r.get("Action") == "Modify" else None))
    want = [(a["action"], a["resource"], a["type"],
             tuple(sorted(p for p in a["properties"] if not p.startswith("@"))) if a["action"] == "Modify" else None)
            for a in approved]
    return sorted(got, key=str) == sorted(want, key=str)


def apply(path, c, p, wait=20, tries=180):
    """Create, check and run the approved change set once. Resume with the same plan after any interruption."""
    receipt = read(path / "deployment.json")
    require(receipt["id"] == p["stack"] and receipt["config"] in (p["previous_config"], p["config"]), "plan_changed")
    intent = path / "update-intent.json"
    prior = read(intent) if intent.exists() else None
    require(not prior or prior["plan_sha256"] == p["plan_sha256"], "reconcile_prior_update")
    name = "mw-" + p["plan_sha256"][:40]
    cloud.identity(c)
    row = cloud.stack(c, p["stack"])
    require(row and cloud.owned(row, receipt["plan_sha256"]) == p["stack"], "stack_changed")
    if not prior:
        require(row["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE"), "stack_not_ready")
        require(sha(encode(live_template(c, p["stack"]))) == p["deployed_template_sha256"], "stack_template_changed")
        template = (path / "update-template.json").read_bytes()
        require(sha(template) == p["template_sha256"], "plan_changed")
        save(intent, dict(plan_sha256=p["plan_sha256"], change_set=name))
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
    if cs["ExecutionStatus"] == "AVAILABLE":
        if not matches(cs.get("Changes", []), p["changes"]):
            cloud.aws(c, "cloudformation", "delete-change-set", "--stack-name", p["stack"], "--change-set-name", name)
            intent.unlink()
            raise Invalid("change_set_differs_from_plan")
        cloud.aws(c, "cloudformation", "execute-change-set", "--stack-name", p["stack"], "--change-set-name", name,
                  "--client-request-token", name)
    else:
        require(cs["ExecutionStatus"] in ("EXECUTE_IN_PROGRESS", "EXECUTE_COMPLETE"), "change_set_not_run")
    for _ in range(tries):
        row = cloud.stack(c, p["stack"])
        require(row and cloud.owned(row, receipt["plan_sha256"]) == p["stack"], "stack_changed")
        status = row["StackStatus"]
        if status == "UPDATE_COMPLETE":
            outputs = {k["OutputKey"]: k["OutputValue"] for k in row["Outputs"]}
            require(outputs["InstanceId"] == receipt["instance"] and outputs.get("VolumeId") == receipt["volume"],
                    "host_changed")
            return dict(state="updated", stack=p["stack"], instance=receipt["instance"], fields=p["fields"])
        require(status in ("UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS"),
                "inspect_cloudformation_events_before_retry")
        time.sleep(wait)
    raise Invalid("stack_update_pending_resume_same_plan")
