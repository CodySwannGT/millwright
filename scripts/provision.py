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
import time
import xml.parsers.expat
from pathlib import Path


def run(*args, **kw):
    p = subprocess.run(args, capture_output=True, timeout=360, **kw)
    if p.returncode:
        raise RuntimeError(
            f"command {Path(args[0]).name} failed ({p.returncode}): " + p.stderr.decode()[-500:]
        )
    return p.stdout.decode()


def launchctl(*args):
    return not subprocess.run(["launchctl", *args], capture_output=True).returncode


def schedule(prefix, home, label, file, data=None):
    """Have the definition of a service replaced by a launchd job of its own, as soon as nothing runs here. This may run
    below that service itself, for example when `millwright provision` asked for it. Return whether that is under way."""
    folder, job = prefix / "service-renewal", label + ".renew"
    domain, unit = "gui/" + str(os.getuid()), file.with_name(job + ".plist")
    try:
        record = json.loads((folder / "state.json").read_bytes())
        going = record["label"] == label and record["state"] in ("waiting", "renewing", "returning")
    except (OSError, ValueError, KeyError, TypeError):
        going = False
    if data is None and not going:
        return False
    if not going:
        program = (prefix / "current").resolve() / "scripts/renew_service.py"
        if not program.exists():
            raise ValueError("update this installation first, it cannot renew its service yet")
        before = file.read_bytes()
        folder.mkdir(mode=0o700, exist_ok=True)
        new = dict(label=label, home=str(home), file=str(file), state="waiting", since=round(time.time()), at=round(time.time()),
                   **{k: hashlib.sha256(v).hexdigest() for k, v in (("before", before), ("after", data))})
        # The record comes last. Without it the rest means nothing.
        for name, content in (("renew_service.py", program.read_bytes()), ("before.plist", before), ("after.plist", data),
                              ("state.json", json.dumps(new).encode())):
            path = folder / ("." + name + ".new")
            path.write_bytes(content)
            path.replace(folder / name)
    if going and unit.exists() and launchctl("print", domain + "/" + job):
        return True
    unit.write_bytes(plistlib.dumps(dict(
        Label=job, ProgramArguments=[sys.executable, "-IB", str(folder / "renew_service.py"), str(folder)], RunAtLoad=True,
        KeepAlive=dict(SuccessfulExit=False), ThrottleInterval=15,
        EnvironmentVariables=dict(MW_HOME=str(home), PATH=os.environ["PATH"]))))
    launchctl("bootout", domain + "/" + job)  # One that has ended can still be listed.
    for left in reversed(range(5)):
        if launchctl("bootstrap", domain, str(unit)):
            break
        if not left:
            raise RuntimeError("launchctl could not start the renewal, run this again")
        time.sleep(1)
    return True


def register(prefix, home, cfg):
    """Return the labels of the services, and those whose definition is being renewed."""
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
    scheduled = []
    for label, argv in commands.items():
        old = None
        if platform.system() == "Darwin":
            directory = Path.home() / "Library/LaunchAgents"
            file = directory / (label + ".plist")
            unit = dict(
                Label=label,
                ProgramArguments=argv,
                RunAtLoad=True,
                KeepAlive=True,
                ThrottleInterval=15,
                EnvironmentVariables=env,
            )
            if label == key:
                # Without this macOS gives the service, and everything it starts, less processor time and disk: the
                # same tests took twice as long. Nobody waits for the updater, so that one keeps the limit.
                if schedule(prefix, home, label, file):
                    scheduled.append(label)
                    continue
                if file.exists():
                    try:
                        old = plistlib.loads(file.read_bytes())
                    except (ValueError, plistlib.InvalidFileException, xml.parsers.expat.ExpatError):
                        old = None  # Refused below.
                    # Set up before the key was known here. It keeps what it runs with: its own Python and PATH.
                    try:
                        if dict(old, ProgramArguments=[argv[0], *old["ProgramArguments"][1:]],
                                EnvironmentVariables=dict(old["EnvironmentVariables"], PATH=env["PATH"])) != unit:
                            old = None
                    except (KeyError, TypeError, ValueError):
                        old = None
                unit = dict(old or unit, ProcessType="Interactive")
            data = plistlib.dumps(unit)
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
        if old is not None:
            schedule(prefix, home, label, file, data)
            scheduled.append(label)
            continue
        if file.exists() and file.read_bytes() != data:
            raise ValueError("existing unit differs, reconcile before replacing")
        if not file.exists():
            file.write_bytes(data)
        if subprocess.run(check, capture_output=True).returncode:
            run(*add)
        run(*check)
    return list(commands), scheduled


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
        report["services"], scheduled = register(prefix, home, config)
        if scheduled:
            report["scheduled"] = scheduled
    report["next"] = "reconcile integrations, commission worker and verify restart"
    if config.get("autonomous"):
        state = mw("status")["instance"]
        if not state["autonomous"]:
            mw("configure", expected=state["rev"], autonomous=True)
        report["next"] = "verify restart and review admission"
    if report.get("scheduled"):
        report["next"] += ". The service is renewed as soon as nothing runs here. health says under machine when that is done"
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
