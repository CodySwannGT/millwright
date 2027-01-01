"""Plans, deployment receipts and observed readiness for independent Millwright hosts."""

import base64
import json
from pathlib import Path
import shlex
import sys
import tempfile
import time

import factory_cloud as cloud
from factory_common import ID, SCRIPTS, VERSION, Invalid, encode, issue_choices, read, require, run, save, sha, valid


def plan(path, c):
    aws = c["provider"] == "aws"
    p = dict(name=path.name, version=VERSION, provider=c["provider"], config=sha(encode(c)), slots=c["slots"],
             agents=c["agents"], projects=c["projects"], routes=c["routes"], rex=c.get("rex", False),
             tailscale=bool(c.get("tailscaleParameter")), autonomous=False, deployable=True,
             estimate=dict(monthly_usd=None, scope="Existing host. Operating costs are unknown."))
    if aws:
        p.update(cloud.synth(path, c))
        p["target"] = {k: c[k] for k in ("account", "profile", "region", "subnet", "vpc", "az", "ami",
                                          "bucket", "instanceType", "storageGiB", "tailscaleParameter")}
        p["target"]["publicIpv4"] = c.get("publicIpv4", False)
        p["target"]["cpuCredits"] = c.get("cpuCredits", "standard")
        p["ssh_key_sha256"] = sha(c["sshKey"].encode()) if c["sshKey"] else None
        p["backup_recipient"] = c["backupRecipient"] or None
        p["resources"] = [c["instanceType"] + " private EC2, no inbound rules or public IP, outbound via subnet",
                          f"60 GiB encrypted root and retained {c['storageGiB']} GiB encrypted data volume",
                          "Daily data snapshots with 14 retained, EC2 status alarm without a notification target",
                          "Versioned by digest in existing S3 bucket, retained after stack deletion",
                          "Non-root owner service, Docker and manual dispatch"]
        if c.get("publicIpv4"):
            p["resources"][0] = c["instanceType"] + " EC2 with ephemeral public IPv4, no inbound rules"
        if c.get("cpuCredits") == "unlimited":
            p["resources"][0] += ", unlimited CPU credits billed above the baseline"
            p["resources"].append("Alarm when surplus CPU credits are charged, without a notification target")
        p["permissions"] = ["Create stack with IAM roles, EC2, lifecycle snapshots and alarm",
                            "Upload one installation object and read this account's target metadata",
                            "Host can read that object, signal stack, describe volumes and use SSM channels",
                            "Operator uses Systems Manager Run Command as an administrator for live reports"]
        if p["tailscale"]:
            p["permissions"].append("Host can read the named single-use SSM SecureString until removed")
        p["review"] = str(path / "template.json")
        if (path / "inspection.json").is_file():
            p["inspection"] = read(path / "inspection.json")
            require(p["inspection"]["config"] == p["config"], "refresh_inspection_and_plan")
            p["estimate"] = p["inspection"]["estimate"]
            p["deployable"] = 0 <= time.time() - p["inspection"]["observed"] < 86400
        else:
            p["estimate"]["scope"] = "No AWS inspection yet. Run factory inspect before authorization."
            p["deployable"] = False
    else:
        p.update(target={k: c[k] for k in ("host", "hostname", "home", "prefix", "feed")},
                 signer=sha(Path(c["trust"]).read_bytes()),
                 installer=sha((SCRIPTS / "release.py").read_bytes() + (SCRIPTS / "provision.py").read_bytes()),
                 placement="A factory works best on a machine of its own. If other work runs on this one, give the factory a virtual "
                           "machine with reserved processors and memory. A container does not help: its limit holds back the "
                           "factory and not the others.",
                 resources=["Latest signed stable package at the selected remote path", "User service and data home"],
                 permissions=["Named SSH account with private host key verification and controller owner access"])
    p["updates"] = ("A Linux x86-64 host that trusts the public signing key installs each new Millwright release by "
                    "itself. Turn this off with factory updates NAME --off.")
    return dict(p, plan_sha256=sha(encode(p)))


def ssh(c, command):
    return run(["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes",
                "-oForwardAgent=no", c["host"], command], "ssh_operation_failed", timeout=420)


def deploy(path, c, p):
    require(p["deployable"], "refresh_inspection_and_plan")
    if c["provider"] == "aws":
        result = cloud.deploy(path, c, p)
    else:
        cfg = {k: c[k] for k in ("hostname", "home", "prefix", "feed", "trust")}
        with tempfile.TemporaryDirectory(dir=path) as td:
            config = Path(td) / "provision.json"
            save(config, dict(cfg, service=True, setup=dict(slots=c["slots"])))
            data = json.loads(run([sys.executable, "-IB", SCRIPTS / "provision.py", "--config", config,
                                   "--host", c["host"]], "ssh_provision_failed", timeout=480))
        if not data["services"]:
            return dict(state="blocked", next="Resolve target preflight and retry this plan",
                        checks=data["preflight"]["checks"])
        result = dict(state="running", instance=data["instance"], services=data["services"])
    step = "Run factory status for live readiness"
    if c["provider"] == "aws" and not c["sshKey"] and not c["tailscaleParameter"]:
        step += ". Optionally use factory access to enroll private SSH, Rex or Tailscale"
    return dict(result, name=path.name, provider=c["provider"], next=step)


def remote(c, receipt, payload):
    arg = base64.b64encode(encode(payload)).decode()
    require(len(arg) < 12000, "operation_too_large")
    return host(c, receipt, "python3 -IB {prefix}/current/scripts/factory_host.py " + arg)


def host(c, receipt, command):
    """Run one fixed command as the controller owner on the deployed host. It prints JSON."""
    require(receipt["config"] == sha(encode(c)), "deployment_config_changed")
    if c["provider"] == "ssh":
        command = command.format(prefix=shlex.quote(c["prefix"]))
        return json.loads(ssh(c, shlex.join(["env", "MW_HOME=" + c["home"], "sh", "-c", command])))
    command = ("cd /srv/millwright/account && runuser -u millwright -- env HOME=/srv/millwright/account "
               "MW_HOME=/srv/millwright/home PATH=/usr/local/bin:/usr/bin:/bin "
               "XDG_RUNTIME_DIR=/run/user/$(id -u millwright) "
               + shlex.join(["sh", "-c", command.format(prefix="/srv/millwright/platform")]))
    return cloud.remote(c, receipt, command)


def probe(c, receipt, console=None):
    payload = {k: c[k] for k in ("slots", "agents", "projects", "routes")}
    if console:
        # Hosts on 1.37 reject unknown console choices but ignore a separate field.
        from console_host import split
        parts = split(console)
        payload.update(dict(console=parts["options"]) if parts["options"] else {}, direct_sessions=parts["direct"])
    data = remote(c, receipt, dict(payload, op="status", rex=c.get("rex"), tailscale=bool(c.get("tailscaleParameter"))))
    require(data["instance"] == receipt.get("controller", data["instance"]), "changed_controller")
    if c["provider"] == "ssh":
        require(receipt["instance"] == data["instance"], "changed_controller")
    return data


def observe(path, c):
    receipt_file = path / "deployment.json"
    require(receipt_file.exists(), "deployment_unconfirmed_resume_same_plan")
    receipt = read(receipt_file)
    import factory_console
    selected = factory_console.selected(path)
    data = probe(c, receipt, selected)
    checks = []

    def add(key, ok, reason, step, owner="agent", state="blocked", **kw):
        checks.append(dict(id=key, state="ready" if ok else state, reason="observed" if ok else reason,
                           owner="none" if ok else owner, next="" if ok else step, **kw))

    add("infrastructure", data["host"], "host_prerequisites", "Check preflight and Docker on the host.")
    add("storage", data["storage"], "disk_unverified", "Review encryption evidence and free space.")
    add("service", data["service"], "controller_offline", "Inspect the service and scheduler.")
    add("worker", data["worker"], "worker_unqualified", "Verify capacity and run commission --fresh.")
    add("health", data["health"], "health_alert", "Inspect health --controller on this target.")
    if "controller" not in receipt or (data["boot"] and not receipt.get("boot")):
        receipt.update(boot=data["boot"], controller=data["instance"])
        save(receipt_file, receipt)
    add("restart", data["service"] and data["boot"] and receipt.get("boot") != data["boot"],
        "restart_unverified", "After an authorized reboot, check for the same controller on a new boot.", state="unknown")
    if c["provider"] == "aws":
        fresh = cloud.snapshots(c, receipt)
        add("backups", fresh, "snapshot_pending", "Check the daily snapshot policy and last completed snapshot.",
            state="unknown", kind="ebs")
    add("backups", data["backup"], "application_backup_due",
        "Configure an approved age recipient, run backup and check recovery separately.", state="partial", kind="archive")
    if c["provider"] == "aws":
        if (path / "recovery-storage.json").exists():
            import factory_recovery
            ok, cause, step = factory_recovery.archive_report(path, c, receipt)
            add("backups", ok, cause or "offsite_archive_unverified", step, state="partial", kind="s3")
            add("restore", **factory_recovery.drill_status(path, receipt))
        from factory_access import readiness
        data.update(readiness(path, c, receipt))
    for key in ("ssh", "rex", "tailscale"):
        if key == "tailscale" and key in data and data[key] is None:
            add(key, False, "enrollment_pending", "Finish Tailscale sign-in and resume factory access.",
                owner="human", state="partial")
        elif key in data:
            add(key, data[key], "access_unconfirmed", "Check factory access, service status and private enrollment.")
    import factory_updates
    if "updates" not in data:
        # The active release does not know about updates. The updater of a newer one can still be running.
        try:
            data["updates"] = factory_updates.ask(c, receipt, "status")
        except (Invalid, ValueError):
            data["updates"] = dict(state="held", reason="check_failed")
    ok, reason, step, owner, state, extra = factory_updates.readiness(path.name, data["updates"])
    add("updates", ok, reason, step, owner, state, **extra)
    ok, reason, step, owner, state, extra = factory_updates.starvation(data["updates"])
    add("cpu", ok, reason, step, owner, state, **extra)
    if c["provider"] == "aws":
        for key, ok, reason, step, owner, state, extra in factory_console.readiness(path.name, selected, data):
            add(key, ok, reason, step, owner, state, **extra)
    for key, ok in data["agents"].items():
        step = "Authorize the worker profile separately and use profile probe after sign-in."
        flag = "--openai" if key == "codex" else "--anthropic"
        step = f"Check a dedicated login with millwright login --factory {path.name} {flag} --check. " + step
        add(key, ok, "agent_access_unverified", step, owner="human", state="unknown")
    for key, ok in data["routes"].items():
        if not ok:
            add("route", False, "route_missing", "Review provider consent and configure the route.", "human", route=key)
        else:
            add("route", key in data["verified_routes"], "route_unverified",
                "Check the mission's intake, capability or integration evidence for each required action.",
                state="unknown", route=key)
    if not data["projects"]:
        add("project", False, "no_projects", "Identify an approved repository for ingestion.", state="unknown")
    for p in data["projects"]:
        if p["state"] == "missing":
            add("project", False, "project_missing", "Preview adoption of the approved checkout.",
                state="unknown", project=p["name"])
        else:
            add("project", not p["gaps"], "missing_sources", "Resolve unavailable project mirrors.", project=p["name"])
            add("mission", p["state"] in ("ready", "restricted"), "mission_gaps",
                "Review mission status on the target.", "human" if p["human"] else "agent",
                p["state"], project=p["name"], human=p["human"], agent=p["agent"])
    add("autonomous", data["autonomous"], "manual_dispatch", "Keep manual dispatch until explicitly delegated.",
        "none", "restricted")
    states = {x["state"] for x in checks}
    state = "blocked" if "blocked" in states else "partial" if states & {"partial", "unknown"} else "ready"
    return dict(name=path.name, provider=c["provider"], observed=int(time.time()), state=state,
                autonomous=data["autonomous"], checks=checks)


def adopt(path, c, cfg, approval):
    require(isinstance(cfg, dict) and set(cfg) <= {"id", "repos", "branch", "missions", "issue_ownership"}
            and cfg.get("issue_ownership", "factory") in ("factory", "shared")
            and valid(ID, cfg.get("id")) and valid(ID, cfg.get("branch", "main"))
            and isinstance(cfg.get("repos"), dict) and cfg["repos"], "invalid_adoption")
    for key, target in cfg["repos"].items():
        require(valid(ID, key) and valid(r"/[A-Za-z0-9._/-]+", target), "remote_local_paths_only")
    receipt = read(path / "deployment.json")
    require("controller" in receipt, "run_factory_status")
    for choice in issue_choices(cfg["id"], cfg.get("issue_ownership"), approval):
        project = dict(cfg, issue_ownership=choice)
        proposal = dict(name=path.name, target=receipt["controller"], project=project,
                        effect="Inventory and mirror local Git sources on the target. No client checkout writes.")
        expected = sha(encode(proposal))
        if approval is None:
            import enroll_placement
            status = read(path / "status.json") if (path / "status.json").is_file() else {}
            here = {x["project"] for x in status.get("checks", []) if x["id"] == "project" and "project" in x
                    and x["reason"] != "project_missing"} - {cfg["id"]}
            why = ["This command cannot compare who can open the projects. The list comes from the last status."]
            return dict(proposal, placement=enroll_placement.ask(cfg["id"], here, why), plan_sha256=expected)
        if approval == expected:
            # Older hosts ignore unknown project fields. Require an ownership-aware host.
            return remote(c, receipt, dict(op="adopt-v2", project=project, instance=receipt["controller"], approval=approval))
    raise Invalid("approval_mismatch")
