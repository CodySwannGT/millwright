"""Manage independent factories from a workstation. Never starts a local controller."""

import argparse
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_common import (Invalid, NAME, REGION, directory, encode, example, lock, private, read, require,
                            save, sha, valid, validate)


def parse():
    parser = argparse.ArgumentParser(prog="millwright factory", description=__doc__,
                                     epilog="Also see factory agent --help and factory mcp --help.")
    cmds = parser.add_subparsers(dest="op", required=True)
    cmds.add_parser("list", help="List locally registered factories without contacting them")
    cmds.add_parser("example", help="Print a configuration template").add_argument("provider", choices=["aws", "ssh", "access", "console"])
    discover = cmds.add_parser("discover", help="Read one AWS discovery scope without registering a factory")
    discover.add_argument("--region", required=True)
    discover.add_argument("--profile", default="")
    discover.add_argument("--account", help="Verify this caller account ID before reading the selected scope")
    discover.add_argument("--scope", choices=("identity", "organization", "control-tower", "resources"),
                          default="resources", help="Default resources. Use the landing zone home region for Control Tower")
    discover.add_argument("--parent", help="Read direct children of this root or OU in organization scope")
    access = cmds.add_parser("access", help="Preview or apply optional private access on a deployed AWS factory")
    access.add_argument("name")
    mode = access.add_mutually_exclusive_group(required=True)
    mode.add_argument("--config", type=Path, help="Private access configuration with an SSH public key")
    mode.add_argument("--disable", action="store_true", help="Withdraw managed access and log out of Tailscale")
    access.add_argument("--approve", help="Apply this reviewed access digest")
    access.add_argument("--login", action="store_true", help="Open an interactive Tailscale sign-in on this workstation")
    console = cmds.add_parser("console", help="Preview or apply optional Rex sessions to watch, ask or work on a factory")
    console.add_argument("name")
    mode = console.add_mutually_exclusive_group(required=True)
    mode.add_argument("--config", type=Path, help="Select the observe view, the converse agent and direct agent sessions")
    mode.add_argument("--check", action="store_true", help="Ask the live agent one test question. Uses its subscription")
    mode.add_argument("--disable", action="store_true", help="End the managed sessions and remove their service")
    console.add_argument("--approve", help="Apply this reviewed console digest")
    updates = cmds.add_parser("updates", allow_abbrev=False,
                              help="Read or configure automatic Millwright updates. On by default")
    updates.add_argument("name")
    mode = updates.add_mutually_exclusive_group()
    mode.add_argument("--on", action="store_true", help="Follow new releases again, also after a manual rollback")
    mode.add_argument("--off", action="store_true", help="Stay on the installed release")
    mode.add_argument("--windows", type=Path, help="Review UTC reservations and priority job journals from JSON")
    mode.add_argument("--hold", action="store_true", help="Decline new releases without changing work or rollback")
    mode.add_argument("--release-hold", action="store_true", help="End only the eligibility hold")
    mode.add_argument("--rpc", action="store_true", help="Read one operator update hold request from stdin")
    updates.add_argument("--reason", help="Short public reason for this hold. Never include secrets")
    condition = updates.add_mutually_exclusive_group()
    condition.add_argument("--until", help="UTC deadline for --hold, e.g. 2027-01-01T09:00:00Z")
    condition.add_argument("--until-healthy", action="store_true", help="End on a new alert-free controller check")
    updates.add_argument("--approve", help="Apply this reviewed updates digest")
    login = cmds.add_parser("login", prog="millwright login", allow_abbrev=False,
                            help="Sign in to Codex or Claude Code on a local or remote factory",
                            description="Sign in from a private terminal. No project access or jobs are enabled.")
    select = login.add_mutually_exclusive_group()
    select.add_argument("--openai", dest="agent", action="store_const", const="codex", help="Use Codex device login")
    select.add_argument("--anthropic", dest="agent", action="store_const", const="claude", help="Use Claude Code login")
    destination = login.add_mutually_exclusive_group()
    destination.add_argument("--factory", dest="name", help="Registered remote factory name")
    destination.add_argument("--local", action="store_true", help="Use this machine's existing MW_HOME controller")
    login.add_argument("--ssh-config", type=Path, help="Use a trusted OpenSSH config instead of the factory login.ssh")
    login.add_argument("--check", action="store_true", help="Check the selected login or all configured agents offline")
    import factory_github
    factory_github.options(cmds)
    recovery = cmds.add_parser("recovery", help="Preview or enable independent encrypted AWS factory backups")
    recovery.add_argument("name")
    mode = recovery.add_mutually_exclusive_group(required=True)
    mode.add_argument("--storage", action="store_true", help="Provision a private versioned backup bucket")
    mode.add_argument("--recipient", help="Schedule exports to this public age recipient")
    mode.add_argument("--drill", metavar="IMAGE_ID", help="Rehearse a restore in a trusted local Docker image")
    staging = recovery.add_mutually_exclusive_group()
    staging.add_argument("--staging-plan", type=Path, help="Move a scheduled export's temporary tar to a pinned Linux volume")
    staging.add_argument("--reset-staging", action="store_true", help="Return temporary tar storage to the controller volume")
    recovery.add_argument("--identity", type=Path, help="Private age identity file, only for an explicit drill")
    recovery.add_argument("--approve", help="Apply this exact storage or schedule proposal")
    for op, desc in {
        "init": "Register one operator configuration locally",
        "prepare": "Install optional CDK dependencies and cache the verified Linux package",
        "inspect": "Check AWS account, target and list pricing without creating resources",
        "plan": "Synthesize a local proposal. Review its files before authorizing",
        "show": "Read the saved deployment plan or in-place update",
        "deploy": "Apply an approved plan once. Resume with the same digest",
        "status": "Read current service and onboarding checks on the target",
        "steps": "Read the last cached status offline",
        "adopt": "Preview adoption of existing target repositories. Supply --approve to apply"
    }.items():
        sub = cmds.add_parser(op, help=desc)
        sub.add_argument("name")
        if op in ("init", "adopt"):
            sub.add_argument("--config", type=Path, required=True)
        if op == "show":
            sub.add_argument("--update", action="store_true", help="Read the last in-place update proposal")
        if op == "plan":
            sub.add_argument("--config", type=Path,
                             help="Propose this changed configuration for a deployed AWS host, changed in place")
        if op in ("deploy", "adopt"):
            sub.add_argument("--approve", required=op == "deploy")
        if op == "prepare":
            sub.add_argument("--feed", type=Path, help="Use a local, signed Linux feed")
            sub.add_argument("--signer", help="Independently trusted SHA256 of private feed public PEM")
    return parser.parse_args()


def handle(a):
    if a.op == "github":
        import factory_github
        return factory_github.handle(a)
    if a.op == "example":
        if a.provider == "access":
            return dict(sshKey="", deviceKeys={}, rex=False, tailscaleLogin="", tailnet="")
        if a.provider == "console":
            import factory_console
            return dict(factory_console.COMPLETE)
        return example(a.provider)
    if a.op == "discover":
        from factory_cloud import discover
        require(valid(REGION, a.region) and valid(r"[A-Za-z0-9_.-]{0,100}", a.profile), "invalid_target")
        c = dict(region=a.region, profile=a.profile)
        if a.account is not None:
            require(valid(r"[0-9]{12}", a.account), "invalid_account")
            c["account"] = a.account
        if a.parent is not None:
            require(a.scope == "organization" and valid(r"(?:r-[a-z0-9]{4,32}|ou-[a-z0-9]{4,32}-[a-z0-9]{8,32})",
                                                        a.parent), "invalid_organization_parent")
        return discover(c, a.scope, a.parent)
    if a.op == "login" and a.local:
        from factory_login import local
        return local(a)
    base = directory()
    if a.op == "list":
        return [x.name for x in sorted(base.iterdir()) if valid(NAME, x.name) and not x.is_symlink()
                and (x / "factory.json").is_file()]
    if a.op == "login" and a.name is None:
        deployed = [p.name for p in base.iterdir() if valid(NAME, p.name) and not p.is_symlink()
                    and (p / "deployment.json").is_file() and (p / "factory.json").is_file()]
        from factory_login import local, local_home
        if (local_home() / "state.db").is_file():
            require(not deployed, "specify_local_or_factory")
            return local(a)
        require(len(deployed) == 1, "specify_factory")
        a.name = deployed[0]
    require(valid(NAME, a.name), "invalid_factory_name")
    path = base / a.name
    if a.op == "init":
        path.mkdir(mode=0o700, exist_ok=True)
    require(path.is_dir(), "unknown_factory")
    private(path)
    if a.op == "login":
        from factory_login import login
        return login(path, validate(read(path / "factory.json")), a)
    fd = lock(path)
    try:
        return operate(a, path)
    finally:
        os.close(fd)


def update(path, c, approve):
    """Apply one approved in-place update, then let the saved configuration and receipt follow the host."""
    import factory_update
    saved = read(path / "update-plan.json")
    new = validate(saved.pop("proposed"))
    receipt_file = path / "deployment.json"
    receipt = read(receipt_file)
    factory_update.check_plan(new, saved, receipt, approve)
    intent = path / "update-intent.json"
    history = receipt.get("updates", [])
    if intent.exists():
        require(read(intent)["plan_sha256"] == approve, "reconcile_prior_update")
    if receipt["config"] == saved["config"]:
        # The receipt is the commit point. A retry can finish either remaining local write.
        require(len(history) == saved["prior_updates"] + 1 and history[-1]["plan_sha256"] == approve,
                "reconcile_prior_update")
        if c != new:
            require(intent.exists() and sha(encode(c)) == saved["previous_config"], "plan_changed")
            save(path / "factory.json", new)
        intent.unlink(missing_ok=True)
        return dict(receipt, replayed=True, next="Historical update. Run factory status for live readiness.")
    require(sha(encode(c)) == saved["previous_config"], "plan_changed")
    if not intent.exists():
        require(factory_update.plan(path, new, c, receipt) == saved, "plan_changed")
    result = factory_update.apply(path, new, saved)
    # Receipt first: host commands compare it with the saved configuration, which follows at once.
    receipt.update(config=saved["config"], updates=history + [
        dict(plan_sha256=approve, fields=saved["fields"], at=int(time.time()), confirmed=result["confirmed"])])
    save(receipt_file, receipt)
    save(path / "factory.json", new)
    intent.unlink(missing_ok=True)
    return dict(result, name=path.name, next="Run factory status for live readiness.")


def operate(a, path):
    config = path / "factory.json"
    if a.op == "init":
        c = validate(read(a.config))
        if config.exists():
            require(c == read(config), "factory_config_conflict")
        else:
            save(config, c)
        return dict(name=a.name, provider=c["provider"], next="prepare" if c["provider"] == "aws" else "plan")
    c = validate(read(config))
    if a.op == "show" and a.update:
        import factory_update
        saved = read(path / "update-plan.json")
        new = validate(saved.pop("proposed"))
        factory_update.check_plan(new, saved, read(path / "deployment.json"), saved["plan_sha256"])
        return saved
    if a.op in ("steps", "show"):
        return read(path / ("plan.json" if a.op == "show" else "status.json"))
    if a.op in ("prepare", "inspect"):
        import factory_cloud as cloud
        require(c["provider"] == "aws", "aws_only")
        return cloud.prepare(path, a) if a.op == "prepare" else cloud.inspect(path, c)
    from factory_control import plan, deploy, observe, adopt
    if a.op == "plan":
        if a.config is not None:
            # The saved configuration stays until the host matches the new one, so host commands keep working.
            import factory_update
            new = validate(read(a.config))
            require((path / "deployment.json").exists(), "deploy_first")
            p = factory_update.plan(path, new, c, read(path / "deployment.json"))
            save(path / "update-plan.json", dict(p, proposed=new))
            return p
        p = plan(path, c)
        save(path / "plan.json", p)
        return p
    if a.op == "deploy" and (path / "update-plan.json").exists() and \
            read(path / "update-plan.json")["plan_sha256"] == a.approve:
        return update(path, c, a.approve)
    if a.op == "deploy":
        approved = read(path / "plan.json")
        require(valid(r"[a-f0-9]{64}", a.approve) and approved["plan_sha256"] == a.approve, "approval_mismatch")
        receipt = path / "deployment.json"
        if receipt.exists():
            previous = read(receipt)
            require(previous["plan_sha256"] == a.approve and previous["config"] == sha(encode(c)),
                    "existing_deployment")
            return dict(previous, replayed=True, next="Historical receipt. Run factory status for live readiness.")
        require(plan(path, c) == approved, "plan_changed")
        result = deploy(path, c, approved)
        if result["state"] == "running":
            result.update(plan_sha256=a.approve, config=sha(encode(c)), deployed=int(time.time()))
            save(receipt, result)
        return result
    if a.op == "recovery":
        from factory_recovery import recovery
        return recovery(path, c, a)
    if a.op == "access":
        from factory_access import access
        return access(path, c, None if a.disable else read(a.config), a.approve, a.login)
    if a.op == "console":
        from factory_console import console
        return console(path, c, a)
    if a.op == "updates":
        from factory_updates import updates
        return updates(path, c, a)
    if a.op == "adopt":
        return adopt(path, c, read(a.config), a.approve)
    status = observe(path, c)
    save(path / "status.json", status)
    return status


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(dict(schema=1, ok=True, result=handle(parse())), indent=2))
    except Exception as e:
        # Never expose credentials, session parameters, user data or subprocess output.
        reason = str(e) if isinstance(e, Invalid) else "operator_input_or_transport_error"
        print(json.dumps(dict(schema=1, ok=False, reason=reason)))
        sys.exit(2)
