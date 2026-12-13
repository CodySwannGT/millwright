#!/usr/bin/env python3
"""Stage a signed channel and reconcile user service on an SSH alias or this host."""

import argparse
import base64
import hashlib
import json
import os
import platform
import plistlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def run(*args, **kw):
    p = subprocess.run(args, capture_output=True, timeout=360, **kw)
    if p.returncode:
        raise RuntimeError(
            f"command {Path(args[0]).name} failed ({p.returncode}): " + p.stderr.decode()[-500:]
        )
    return p.stdout.decode()


def register(prefix, home, cfg):
    key = "org.millwright." + hashlib.sha256(str(home).encode()).hexdigest()[:16]
    env = dict(MW_HOME=str(home), PATH=os.environ["PATH"])
    commands = {key: [sys.executable, str(prefix / "supervise.py"), str(prefix)]}
    if cfg.get("watch"):
        commands[key + ".updates"] = [
            sys.executable,
            str(prefix / "recovery.py"),
            "watch",
            "--prefix",
            str(prefix),
            "--feed",
            cfg["feed"],
            "--channel",
            cfg.get("channel", "stable"),
        ]
    for label, argv in commands.items():
        if platform.system() == "Darwin":
            directory = Path.home() / "Library/LaunchAgents"
            file = directory / (label + ".plist")
            data = plistlib.dumps(
                dict(
                    Label=label,
                    ProgramArguments=argv,
                    RunAtLoad=True,
                    KeepAlive=True,
                    ThrottleInterval=15,
                    EnvironmentVariables=env,
                )
            )
            domain = "gui/" + str(os.getuid())
            add = ["launchctl", "bootstrap", domain, str(file)]
            check = ["launchctl", "print", domain + "/" + label]
        else:
            directory = Path.home() / ".config/systemd/user"
            file = directory / (label + ".service")
            if any(re.search(r"[^a-zA-Z0-9:._+=/,-]", x) for x in [*env.values(), *argv]):
                raise ValueError("unsafe service argument")
            data = (
                "[Unit]\nDescription=Millwright\n[Service]\nEnvironment=PATH="
                + env["PATH"]
                + "\nEnvironment=MW_HOME="
                + str(home)
                + "\nExecStart="
                + " ".join(argv)
                + "\nRestart=always\nRestartSec=15\n[Install]\nWantedBy=default.target\n"
            ).encode()
            add = ["systemctl", "--user", "enable", "--now", file.name]
            check = ["systemctl", "--user", "is-active", file.name]
        directory.mkdir(parents=True, exist_ok=True)
        if file.exists() and file.read_bytes() != data:
            raise ValueError("existing unit differs, reconcile before replacing")
        if not file.exists():
            file.write_bytes(data)
        if subprocess.run(check, capture_output=True).returncode:
            run(*add)
        run(*check)
    return list(commands)


def local(config):
    os.umask(0o077)
    prefix = Path(config["prefix"]).resolve()
    home = Path(config["home"]).resolve()
    if platform.node() != config["hostname"] or os.getuid() == 0:
        raise RuntimeError("wrong host or privileged account")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "bootstrap.py").write_bytes(base64.b64decode(config["installer"]))
        (d / "trust.pem").write_text(config["public"])
        run(
            sys.executable,
            d / "bootstrap.py",
            "install",
            "--prefix",
            prefix,
            "--feed",
            config["feed"],
            "--trust",
            d / "trust.pem",
            "--channel",
            config.get("channel", "stable"),
        )

    def mw(op, **kw):
        return json.loads(
            run(
                prefix / "current/bin/millwright", op, json.dumps(kw), env=dict(os.environ, MW_HOME=str(home))
            )
        )["result"]

    s = mw("setup", **config.get("setup", {}))
    check = mw(
        "preflight", hostname=config["hostname"], disk=config.get("disk", 2**30),
        ram=config.get("ram", 2**31), profiles=config.get("profiles", [])
    )
    report = dict(instance=s["uuid"], preflight=check, services=[], next="resolve failed prerequisites")
    if not check["ready"]:
        report["next"] = "resolve host checks or run profile.probe for " + ", ".join(
            k for k, ok in check["native_logins"].items() if not ok)
        return report
    if config.get("restore"):
        options = config["restore"]
        if not any(r["source"] == options["sha256"] for r in mw("list", kind="restore")):
            mw("restore", **options)
        report["instance"] = mw("setup")["uuid"]
    if config.get("limits"):
        mode = config.get("setup",{}).get("mode","economical")
        current = next((v for v in mw("list",kind="allowance") if v["id"] == "factory"), {})
        if current.get("limits") != config["limits"] or current.get("mode") != mode:
            if current and (current.get("limits") or current.get("rev") != 1):
                raise RuntimeError("factory policy changed, reconcile using cost.policy")
            mw("cost.policy",id="factory",mode=mode,limits=config["limits"],expected=current.get("rev",0))
    # References are selections, never authorizations to contact external systems.
    for kind, field in (("project","projects"),("grant","vault_refs"),("route","routes")):
        if config.get(field):
            existing = {v["id"] for v in mw("list",kind=kind) if v.get("enabled",True)}
            missing = sorted(set(config[field]) - existing)
            if missing:
                report["next"] = "configure " + field + " and rerun"
                report["missing"] = missing
                return report
    if config.get("service"):
        report["services"] = register(prefix, home, config)
    report["next"] = "reconcile integrations, commission worker and verify restart"
    if config.get("autonomous"):
        state = mw("status")["instance"]
        if not state["autonomous"]:
            mw("configure", expected=state["rev"], autonomous=True)
        report["next"] = "verify restart and review admission"
    return report


def provision(config, host=None):
    cfg = json.loads(Path(config).read_text())
    cfg["installer"] = base64.b64encode(Path(__file__).with_name("release.py").read_bytes()).decode()
    cfg["public"] = Path(cfg["trust"]).read_text()
    if not host:
        return local(cfg)
    if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.@-]*", host):
        raise ValueError("invalid SSH alias")
    code = Path(__file__).read_text() + "\nprint(json.dumps(local(" + repr(cfg) + ")))"
    result = run(
        "ssh",
        "-T",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oClearAllForwardings=yes",
        host,
        "python3 -I - remote",
        input=code.encode(),
    )
    return json.loads(result)


if __name__ == "__main__" and sys.argv[1:] != ["remote"]:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host")
    parser.add_argument("--config")
    parser.add_argument("--guide", action="store_true")
    args = parser.parse_args()
    if args.guide:
        out = Path(args.config or "provision.json")
        cfg = {k: input(k + " > ") for k in ("hostname", "home", "prefix", "feed", "trust")}
        cfg["setup"] = dict(label=input("Instance label [private] > ") or "private",
                            slots=int(input("Concurrent heavy jobs [1] > ") or "1"),
                            mode=input("Operating mode [economical] > ") or "economical")
        cfg["channel"] = input("Update channel [stable] > ") or "stable"
        cfg["limits"] = json.loads(input('Budget limits as JSON [{"cash":0}] > ') or '{"cash":0}')
        for key, prompt in (("projects","Adopted Git project IDs"), ("vault_refs","Vault references"),
                            ("profiles","Official client profile IDs"),("routes","Communication and reporting route IDs")):
            cfg[key] = input(prompt + " (space separated, empty for none) > ").split()
        for key in ("service", "watch", "autonomous"):
            cfg[key] = input("Enable " + key + " after prerequisites? [no] > ").strip().lower() == "yes"
        with out.open("x") as f:
            json.dump(cfg, f, indent=2)
        print("Saved without activation", out)
    else:
        print(json.dumps(provision(args.config, args.host)))
