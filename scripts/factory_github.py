"""Optional GitHub App registration and owner operations on an existing controller."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from urllib.parse import urlencode

from enroll import destination
from enroll_github import LOGIN
from factory_common import ID, SCRIPTS, Invalid, directory, encode, read, require, sha, unique, valid

EXAMPLE = dict(id="garden-web", project="garden", repo="web", app_id=123456, installation_id=234567,
               gateway="/srv/github-client/client.json", operation="garden-web-installation",
               actions=["fetch", "sync"])


def options(cmds):
    p = cmds.add_parser("github", allow_abbrev=False, help="Connect one enrolled repository to a private GitHub App",
                        description="Choose --local or --factory for controller operations. Never supply a key or token.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--example", action="store_true",
                      help="Print a read-only template inheriting project issue_ownership (factory or shared)")
    mode.add_argument("--manifest", type=Path, help="Build a GitHub registration link from a file of selected actions")
    mode.add_argument("--config", type=Path, help="Preview or apply a nonsecret GitHub App binding")
    mode.add_argument("--check", metavar="ID", help="Probe an existing binding without publishing")
    mode.add_argument("--disable", metavar="ID", help="Preview or apply withdrawal of a binding")
    p.add_argument("--organization", help="Register under this GitHub organization with --manifest")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--local", action="store_true", help="Use the existing MW_HOME controller")
    target.add_argument("--factory", help="Use a registered remote controller")
    p.add_argument("--ssh-config", type=Path, help="Trusted OpenSSH configuration for this factory")
    p.add_argument("--approve", help="Apply the exact reviewed setup or withdrawal digest")


def configuration(path, manifest):
    data = read(path)
    require(isinstance(data, dict) and set(data) <= EXAMPLE.keys() | {"label", "issue_ownership", "hosted", "installation_permissions",
                                                      "required_success", "required_steps"}
            and "actions" in data and (manifest or EXAMPLE.keys() <= set(data)), "invalid_github_config")
    sys.path.insert(0, str(SCRIPTS.parent / "engine"))
    from core import Error
    from github_app import evidence_policy, installation_pin, issue_scope, permissions
    try:
        grants = permissions(data["actions"])
    except (Error, TypeError, ValueError):
        raise Invalid("invalid_github_actions") from None
    try:
        issue_scope({}, data, {})
        evidence_policy(data, {}, grants)
        installation_pin(data, grants)
    except Error as exc:
        raise Invalid(exc.code) from None
    if not manifest:
        require(all(valid(ID, data[k]) for k in ("id", "project", "repo", "operation"))
                and all(type(data[k]) is int and data[k] > 0 for k in ("app_id", "installation_id"))
                and isinstance(data["gateway"], str) and Path(data["gateway"]).is_absolute()
                and ("label" not in data or isinstance(data["label"], str)), "invalid_github_config")
    return data, grants


def registration(path, organization):
    _, grants = configuration(path, True)
    require(organization is None or valid(LOGIN, organization), "invalid_github_organization")
    base = "https://github.com" + ("/organizations/" + organization if organization else "")
    query = dict(url="https://github.com/CodySwannGT/millwright", webhook_active="false",
                 request_oauth_on_install="false", public="false", **grants)
    return dict(permissions=grants, registration_url=base + "/settings/apps/new?" + urlencode(query),
                next="Review the private App, then install on the selected repository only.")


def rpc(command, op, args, controller=None):
    packet = dict(schema=1, op=op, args=args)
    if controller:
        packet["target"] = controller
    if "approve" in args:
        packet["request"] = "github-" + sha(encode(packet))
    try:
        env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "SSH_AUTH_SOCK", "XDG_RUNTIME_DIR")
               if key in os.environ}
        p = subprocess.run(command, input=encode(packet), capture_output=True, timeout=180, env=env)
        reply = json.loads(p.stdout, object_pairs_hook=unique)
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        raise Invalid("github_transport_error_check_status") from None
    require(isinstance(reply, dict) and reply.get("schema") == 1 and reply.get("target") == op
            and valid("[a-f0-9]{32}", reply.get("instance"))
            and (not controller or reply["instance"] == controller)
            and ("request" not in packet or reply.get("request") == packet["request"]), "unconfirmed_controller")
    if reply.get("ok") is not True:
        reason = reply.get("reason")
        raise Invalid(reason if valid("[a-zA-Z0-9_]{1,100}", reason) else "github_operation_failed")
    require(not p.returncode and isinstance(reply.get("result"), dict), "github_transport_error_check_status")
    return reply


def handle(a):
    if a.example or a.manifest:
        require(not (a.local or a.factory or a.ssh_config or a.approve) and (a.manifest or not a.organization),
                "offline_github_options_only")
        return EXAMPLE if a.example else registration(a.manifest, a.organization)
    require((a.local or a.factory) and a.organization is None, "specify_local_or_factory")
    if a.config:
        op = "github.setup"
        args, _ = configuration(a.config, False)
    else:
        op = "github.status" if a.check is not None else "github.disable"
        args = dict(id=a.check if a.check is not None else a.disable)
        require(valid(ID, args["id"]), "invalid_id")
    if a.approve is not None:
        require(op != "github.status" and valid("[a-f0-9]{64}", a.approve), "invalid_github_approval")
        args["approve"] = a.approve
    try:
        target, transport = destination(a, None if a.local else directory())
    except FileNotFoundError:
        raise Invalid("unknown_factory") from None
    command = ["env", "MW_HOME=" + target["home"], target["cli"], "rpc"]
    if transport:
        command = [*transport, shlex.join(command)]
        controller = target["controller"]
    else:
        db = Path(target["home"]) / "state.db"
        require(db.is_file() and not db.is_symlink() and not db.parent.stat().st_mode & 0o077,
                "existing_local_factory_required")
        controller = rpc(command, "status", {})["instance"]
    return rpc(command, op, args, controller)["result"]
