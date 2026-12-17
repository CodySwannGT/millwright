"""Operator-only subscription login. Never proxy credentials through the controller or an agent."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

from factory_common import Invalid, SCRIPTS, encode, read, require, sha, valid
from login_host import ERRORS


def connection(path, c, config):
    args = ["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes",
            "-oForwardAgent=no", "-oForwardX11=no", "-oConnectTimeout=10", "-oControlPath=none"]
    file = config or path / "login.ssh"
    if config or file.exists() or file.is_symlink():
        require(file.is_file() and not file.is_symlink() and file.stat().st_uid == os.getuid()
                and not file.stat().st_mode & 0o022, "unsafe_ssh_config")
        args.extend(["-F", str(file.absolute())])
    return args, c.get("host", path.name)


def observe(host, agent, command, interactive):
    # Only a direct terminal can receive the provider prompt. Keep it out of the JSON stream.
    if interactive:
        print(f"Signing in on {host}. Use the provider prompt only in this private terminal.", file=sys.stderr)
        rc = subprocess.run(command("login"), stdout=sys.stderr).returncode
        require(rc == 0, ERRORS.get(rc, "login_interrupted_check_status"))
    result = subprocess.run(command("check"), stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=120)
    require(result.returncode == 0, ERRORS.get(result.returncode, "ssh_operation_failed"))
    data = result.stdout.decode().split()
    require(len(data) == 2 and data[0] in ("stored", "missing") and
            valid(r"mw-[a-z0-9-]{1,64}-" + agent, data[1]), "unexpected_login_result")
    state, volume = data
    require(not interactive or state == "stored", "login_readback_failed")
    return dict(state=state, volume=volume)


def local_home():
    return Path(os.environ.get("MW_HOME", Path.home() / ".millwright")).resolve()


def local(a):
    home = local_home()
    require(not a.ssh_config and (home / "state.db").is_file(), "existing_local_factory_required")
    cli = SCRIPTS.parent / "bin/millwright"
    if not cli.exists():
        cli = SCRIPTS.parent / "target/release/millwright"
    status = subprocess.run([cli, "status"], capture_output=True, timeout=30, check=True)
    target = json.loads(status.stdout)["result"]["instance"]["uuid"]
    require(valid(r"[a-f0-9]{32}", target), "invalid_local_controller")
    return perform(a, "local", ["codex", "claude"], target, cli, home)


def login(path, c, a):
    receipt = read(path / "deployment.json")
    target = receipt.get("controller")
    require(receipt.get("config") == sha(encode(c)) and receipt.get("name") == path.name
            and valid(r"[a-f0-9]{32}", target), "run_factory_status")
    cli = c["prefix"] + "/current/bin/millwright" if c["provider"] == "ssh" else "/usr/local/bin/millwright"
    return perform(a, path.name, c["agents"], target, cli, c.get("home", "/srv/millwright/home"),
                   *connection(path, c, a.ssh_config))


def perform(a, name, selected, target, cli, home, ssh=None, host=None):
    require(a.agent or a.check, "select_openai_or_anthropic_or_check")
    agents = [a.agent] if a.agent else selected
    require(agents and set(agents) <= set(selected), "agent_not_selected")
    require(a.check or all(os.isatty(i) for i in (0, 1, 2)), "private_terminal_required")
    source = (SCRIPTS / "login_host.py").read_text() if ssh else None
    result = {}
    for agent in agents:

        def command(mode):
            args = [mode, agent, target, str(cli), str(home)]
            if not ssh:
                return [sys.executable, "-IB", SCRIPTS / "login_host.py", *args]
            return [*ssh, "-T" if mode == "check" else "-t", host,
                    shlex.join(["python3", "-IB", "-c", source, *args])]

        try:
            result[agent] = observe(host or home, agent, command, not a.check)
        except Invalid as error:
            if len(agents) == 1:
                raise
            result[agent] = dict(state="unknown", reason=str(error))
    return dict(name=name, logins=result, scope="Login state only. Profile authorization and probing are separate.")
