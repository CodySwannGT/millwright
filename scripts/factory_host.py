"""Fixed host-side status projection or approved local adoption. Runs as the controller owner."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
# The host runs this file in isolated mode, which leaves out the script's own directory.
sys.path.insert(0, str(ROOT / "scripts"))
BIN = ROOT / ("bin/millwright" if (ROOT / "bin/millwright").is_file() else "target/release/millwright")


def rpc(op, request=None, **args):
    q = dict(schema=1, op=op, args=args)
    if request:
        q["request"] = request
    p = subprocess.run([BIN, "rpc"], input=json.dumps(q), capture_output=True, text=True, timeout=240)
    data = json.loads(p.stdout)
    if not data["ok"]:
        raise ValueError("operation failed")
    return data["result"]


def observe(config):
    instance = rpc("status")["instance"]
    pre = rpc("preflight")
    checks = pre["checks"]
    alerts = rpc("health", controller=True)["alerts"]
    local = next((w for w in rpc("list", kind="worker") if w["id"] == "local"), {})
    qualified = local.get("qualification", {})
    worker = bool(local.get("enabled") and local.get("qualified") and local.get("fingerprint")
                  and qualified.get("generation") == local.get("generation") and qualified.get("readback")
                  and 0 <= time.time() - local["updated"] <= 86400 and config["slots"] == instance["slots"])
    agents = {a: any(p.get("provider") == a and pre["native_logins"].get(p["id"])
                     for p in rpc("list", kind="profile")) for a in config["agents"]}
    registered = {p["id"]: p for p in rpc("list", kind="project", workloads=True)}
    projects = []
    observations = {}
    selected = sorted(set(registered) | set(config["projects"]))
    if len(selected) > 64:
        raise ValueError("narrow project scope")
    for name in selected:
        if name not in registered:
            projects.append(dict(name=name, state="missing"))
        else:
            report = rpc("mission.status", project=name)
            for mission in report["missions"]:
                for check in mission["checks"]:
                    # Intake, a bound operation and an explicit integration can
                    # all refer to the same route. Only count the actual source.
                    proof = check["evidence"]
                    if "route" in proof:
                        revision = proof.get("route_revision") if check["state"] == "ready" else None
                        observations.setdefault((name, proof["route"]), set()).add(revision)
            # A repository that was added later is marked for versions that cannot handle that. Nothing is missing.
            gaps = [why for why in registered[name]["gaps"].values() if why != "needs_a_newer_version"]
            projects.append(dict(name=name, state=report["state"], gaps=bool(gaps),
                                 human=len(report["human"]), agent=len(report["agent"])))
    routes = {r["id"]: r for r in rpc("list", kind="route") if r["enabled"]}
    # Every required action must have succeeded on the current route revision.
    verified = [key for key, r in routes.items() if key in config["routes"]
                and observations.get((r["project"], key)) == {r["rev"]}]
    data = dict(instance=instance["uuid"], boot=pre["boot_session"], autonomous=instance["autonomous"],
                service=not any(a[0] in ("controller_disconnected", "stale_scheduler_proof",
                                         "missing_scheduler_proof") for a in alerts),
                health=not any(x[0] != "backup_overdue" for x in alerts) and not instance.get("paused"),
                backup=not any(x[0].startswith("backup_") for x in alerts), worker=worker,
                storage=bool(checks["disk"] and checks["encryption"]), agents=agents,
                host=all(checks[k] for k in ("identity", "non_root", "platform", "memory", "container", "restart"))
                     and all(checks["tools"].values()),
                projects=projects, routes={k: k in routes for k in config["routes"]}, verified_routes=sorted(verified))
    if config.get("tailscale"):
        result = subprocess.run(["tailscale", "status", "--json"], capture_output=True, timeout=10) if shutil.which(
            "tailscale") else None
        data["tailscale"] = bool(result and result.returncode == 0 and
                                 json.loads(result.stdout)["BackendState"] == "Running")
    if config.get("rex"):
        data["rex"] = bool(shutil.which("rex") and subprocess.run(
            ["rex", "server", "status"], timeout=10, capture_output=True).returncode == 0)
    import update_host
    try:
        data["updates"] = update_host.status(update_host.find())
    except Exception:
        data["updates"] = dict(state="held", reason="check_failed")  # Never lose the rest of the report over this.
    if instance.get("paused") and data["updates"].get("pause") == instance["rev"]:
        data["health"] = not any(x[0] != "backup_overdue" for x in alerts)  # An update pauses new work for a moment.
    if config.get("console") or config.get("direct_sessions"):
        import console_host
        choices = dict(options=config.get("console"), direct=config.get("direct_sessions", ()))
        data["console"] = console_host.status(console_host.merge(choices), instance["uuid"],
                                              "direct_sessions" in config)
    return data


def main(payload):
    if payload["op"] == "status":
        return observe(payload)
    if payload["op"] in ("adopt", "adopt-v2"):
        if rpc("status")["instance"]["uuid"] != payload["instance"]:
            raise ValueError("changed instance")
        project = rpc("project.adopt", request="adopt-" + payload["approval"], **payload["project"])
        result = dict(project=project["id"], mirrors=len(project["mirrors"]), gaps=len(project["gaps"]))
        if payload["op"] == "adopt-v2":
            result["issue_ownership"] = project["issue_ownership"]
        return result
    if payload["op"] == "console":
        import console_host
        return console_host.operate(payload)
    raise ValueError("unsupported operation")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(main(json.loads(base64.b64decode(sys.argv[1], validate=True)))))
    except Exception:
        sys.exit(2)
