"""Preview or install an operator skill, or serve scoped MCP tools for one factory."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from factory_common import Invalid, NAME, VERSION, private
sys.path.insert(0, str(ROOT / "examples/product"))
from mcp_stdio import Server, ToolError, result, serve, tool

SKILL = "millwright-operator"
CLIENTS = {"codex": ".agents", "claude": ".claude"}


def check_owner(info):
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("unsafe_skill_path")


def skill(client, install):
    """Pin each directory. Publish the whole file exclusively, even with concurrent installers."""
    raw = (ROOT / "skills" / SKILL / "SKILL.md").read_bytes()
    parts = (CLIENTS[client], "skills", SKILL)
    home = Path(os.environ.get("HOME", ""))
    if not home.is_absolute():
        raise ValueError("invalid_home")
    plan = dict(path=str(home.joinpath(*parts, "SKILL.md")), sha256=hashlib.sha256(raw).hexdigest())
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(home, flags)
    try:
        for part in parts:
            check_owner(os.fstat(directory))
            if install:
                try:
                    os.mkdir(part, 0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            try:
                child = os.open(part, flags, dir_fd=directory)
            except FileNotFoundError:
                return dict(plan, state="create")
            os.close(directory)
            directory = child
        check_owner(os.fstat(directory))
        try:
            fd = os.open("SKILL.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            if not install:
                return dict(plan, state="create")
            tmp = ".skill-" + secrets.token_hex(12)
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(out, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(tmp, "SKILL.md", src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            finally:
                os.unlink(tmp, dir_fd=directory)
            return dict(plan, state="installed")
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            check_owner(info)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != len(raw)
                    or stream.read(len(raw) + 1) != raw):
                return dict(plan, state="conflict")
        return dict(plan, state="current")
    finally:
        os.close(directory)


def agent(args):
    plans = {}
    for client in ([args.client] if args.client else CLIENTS):
        try:
            plans[client] = skill(client, args.install)
        except (OSError, ValueError):
            plans[client] = dict(state="unsafe_or_inaccessible")
    exe = ROOT / "bin/millwright"
    if not exe.is_file():
        exe = ROOT / "target/release/millwright"
    name = args.name or "<name>"
    launch = [str(exe), "factory", "mcp", "--name", name]
    if args.remote:
        launch.append("--remote")
    label = "millwright-" + name
    register = dict(codex=["codex", "mcp", "add", label, "--", *launch],
                    claude=["claude", "mcp", "add", "--scope", "user", label, "--", *launch])
    config = dict(name=args.name, remote=args.remote, command=launch[0], args=launch[1:], register=register)
    ok = not args.install or plans[args.client]["state"] in ("installed", "current")
    reply = dict(schema=1, ok=ok, result=dict(skills=plans, mcp=config))
    if not ok:
        reply["reason"] = "skill_install_refused"
    print(json.dumps(reply))
    return 0 if ok else 1


# Keep this vocabulary local. Cached free text, capabilities, target addresses,
# credentials, account identifiers and client-selected fields never enter the conversation.
CHECKS = {
    "infrastructure": "Verify the target infrastructure and deployment state.",
    "storage": "Verify the mounted data volume and available capacity.",
    "backups": "Review backup configuration and confirm recoverability.",
    "service": "Check the controller service on the approved host.",
    "worker": "Verify worker enrollment, capacity and qualification.",
    "restore": "Verify a recovery drill in an isolated environment.",
    "restart": "Check service startup and recovery after restart.",
    "ssh": "Check the approved owner key and host identity through the operator.",
    "rex": "Check the configured Rex connection.",
    "tailscale": "Verify private network enrollment and reachability.",
    "observe": "Check the live factory view in the operator's Rex session.",
    "converse": "Check the agent login, its Rex session and one verified test question.",
    "claude_session": "Check the Rex session named claude. The owner signs in there.",
    "codex_session": "Check the Rex session named codex. The owner signs in there.",
    "updates": "Read factory updates NAME for the installed and newest release and what holds an update back.",
    "claude": "Check the Claude Code login and separately verify the authorized worker profile.",
    "codex": "Check the Codex login and separately verify the authorized worker profile.",
    "autonomous": "Review commissioning prerequisites and delegation before enabling automation.",
    "project": "Confirm which project the operator has authorized.",
    "route": "Verify the intended integration and its access scope.",
    "mission": "Review project mission gaps with the owner.",
    "health": "Inspect factory health and unresolved alerts.",
}
STATES = ("ready", "partial", "unknown", "blocked")


def require(condition):
    if not condition:
        raise ToolError("invalid_factory_view")


def view(op, name, data):
    require(isinstance(data, dict) and data["name"] == name and data["provider"] in ("aws", "ssh"))
    public = dict(name=name, provider=data["provider"], cached=op != "status")
    if op == "show":
        require(re.fullmatch("[0-9a-f]{64}", data["plan_sha256"]))
        require(type(data["slots"]) is int and 1 <= data["slots"] <= 128)
        require(type(data["rex"]) is bool and type(data["tailscale"]) is bool)
        price = data["estimate"]["monthly_usd"]
        require(price is None or (type(price) in (float, int) and 0 <= price < float("inf")))
        for field in ("agents", "resources", "permissions"):
            require(isinstance(data[field], list))
            public[field + "_count"] = len(data[field])
        return dict(public, plan_sha256=data["plan_sha256"], slots=data["slots"], rex=data["rex"],
                    tailscale=data["tailscale"], estimated_monthly_usd=price,
                    next="Review the full plan, pricing scope and permissions locally before approval.")
    require(data["state"] in STATES and type(data["autonomous"]) is bool)
    require(type(data["observed"]) is int and data["observed"] > 0)
    require(isinstance(data["checks"], list) and len(data["checks"]) <= 256)
    checks = []
    for i, item in enumerate(data["checks"], 1):
        require(item["state"] in STATES + ("restricted", "off") and item["owner"] in ("human", "agent", "none"))
        require(isinstance(item["id"], str))
        key = item["id"] if item["id"] in CHECKS else "other"
        row = dict(number=i, id=key, state=item["state"], owner=item["owner"])
        if item["state"] not in ("ready", "restricted", "off"):
            row["next"] = CHECKS.get(key, f"Review check {i} locally with millwright factory steps {name}.")
        checks.append(row)
    return dict(public, state=data["state"], autonomous=data["autonomous"], observed=data["observed"],
                checks=checks)


def hold_view(name, data):
    """Only the separately enabled hold tools may show the bounded operator note."""
    from factory_updates import check_decision, hold_advice
    from update_host import hold_revision
    require(data["name"] == name)
    row = data["eligibility"]
    check_decision(row)
    out = dict(name=name, state=row["state"], revision=row["revision"], **hold_advice(row))

    def choice(previous, action):
        hold_revision(previous, action)
        return {k: action[k] for k in ("reason", "operator", "until", "healthy")}

    if row["revision"]:
        out.update(choice(row["previous"], row["action"]), at=row["at"], ended=row["ended"])
    if "waiting" in row:
        out["waiting"] = row["waiting"]
    if "active" in row:
        out["active"] = row["active"]
    if "declined" in row:
        offer = row["declined"]
        out["declined"] = dict(version=offer["version"], release=offer["release"])
    if "proposal" in data:
        plan = data["proposal"]
        require(plan["name"] == name and plan["previous"] == row["revision"])
        require(re.fullmatch("[a-f0-9]{64}", data["plan_sha256"]))
        out.update(proposed=choice(plan["previous"], plan["action"]), plan_sha256=data["plan_sha256"],
                   next="Review the matching full proposal locally before authorizing this digest.")
    return out


HOLD_TOOLS = {"factory_update_eligibility": "eligibility", "factory_update_hold": "hold",
              "factory_update_release": "release"}


class Operator:
    def __init__(self, name, remote, holds=False, approval=None):
        self.name = name
        self.approval = approval
        self.tools = {
            "factory_plan": tool("factory_plan", "Review the last local plan for " + name + ".", {}, True),
            "factory_needs": tool("factory_needs", "Review cached onboarding needs for " + name + ".", {}, True),
        }
        if remote:
            spec = tool("factory_status", "Request a live read-only readiness check for " + name + ".", {}, True)
            spec["annotations"]["openWorldHint"] = True
            self.tools["factory_status"] = spec
        if holds and remote:
            for key, action in HOLD_TOOLS.items():
                write = approval is not None and action != "eligibility"
                how = "Apply the preapproved" if write else "Preview the"
                purpose = {"eligibility": "Read the eligibility hold and declined release",
                           "hold": how + " eligibility hold. Use a short reason without secrets",
                           "release": how + " end of the eligibility hold"}[action]
                fields = {"reason": {"type": "string", "minLength": 1, "maxLength": 240},
                          "until": {"type": "string", "description": "Optional UTC YYYY-MM-DDTHH:MM:SSZ"},
                          "until_healthy": {"type": "boolean"}} if action == "hold" else {}
                spec = tool(key, name + ". " + purpose + ".", fields, not write)
                if fields:
                    spec["inputSchema"]["required"] = ["reason"]
                spec["annotations"]["openWorldHint"] = True
                self.tools[key] = spec

    def invoke(self, name, arguments):
        if name not in self.tools or not isinstance(arguments, dict):
            raise ToolError("invalid_scope")
        schema = self.tools[name]["inputSchema"]
        if set(arguments) - schema["properties"].keys() or not set(schema["required"]) <= arguments.keys():
            raise ToolError("invalid_scope")
        action = HOLD_TOOLS.get(name)
        op = "updates" if action else {"factory_plan": "show", "factory_status": "status", "factory_needs": "steps"}[name]
        approve = self.approval if action in ("hold", "release") else None
        failure = "hold_unconfirmed_read_eligibility" if approve else "factory_read_failed"
        try:
            # Missing state must leave the filesystem untouched even on first use.
            home = Path(os.environ.get("MW_OPERATOR_HOME", Path.home() / ".millwright-operator"))
            require(home.is_absolute())
            private(home)
            private(home / self.name)
            config = home / self.name / "factory.json"
            require(stat.S_ISREG(config.lstat().st_mode))
            command = [sys.executable, "-IB", ROOT / "scripts/factory.py", op, self.name]
            payload = b""
            if action:
                command.append("--rpc")
                if approve:
                    command.extend(["--approve", approve])
                payload = json.dumps(dict(schema=1, op="updates." + action, args=arguments)).encode()
            proc = subprocess.run(command, input=payload, capture_output=True, timeout=90)
            if proc.returncode or len(proc.stdout) > 1048576:
                raise ToolError(failure)
            reply = json.loads(proc.stdout)
            if reply["ok"] is not True:
                raise ToolError(failure)
            if action:
                return result(hold_view(self.name, reply["result"]))
            return result(view(op, self.name, reply["result"]))
        except (Invalid, OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.TimeoutExpired) as exc:
            raise ToolError(failure) from exc


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(required=True, dest="op")
    for op in ("agent", "mcp"):
        p = sub.add_parser(op, allow_abbrev=False)
        p.add_argument("--name", required=op == "mcp")
        p.add_argument("--remote", action="store_true", help="Permit online status checks for this factory")
        if op == "agent":
            p.add_argument("--client", choices=CLIENTS)
            p.add_argument("--install", action="store_true")
        else:
            p.add_argument("--update-holds", action="store_true", help="Enable eligibility status and previews")
            p.add_argument("--approve-hold", help="Permit one exact update hold or release digest")
    a = parser.parse_args()
    if a.name is not None and not re.fullmatch(NAME, a.name):
        parser.error("invalid factory name")
    if a.op == "agent":
        if a.install and not a.client:
            parser.error("--install requires --client")
        return agent(a)
    if a.update_holds and not a.remote:
        parser.error("--update-holds requires --remote")
    if a.approve_hold is not None and not (a.update_holds and re.fullmatch("[a-f0-9]{64}", a.approve_hold)):
        parser.error("--approve-hold requires --update-holds and an exact reviewed digest")
    serve(Server(Operator(a.name, a.remote, a.update_holds, a.approve_hold), "millwright-operator", VERSION))


if __name__ == "__main__":
    sys.exit(main())
