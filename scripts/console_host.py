"""Keep the operator's optional Rex sessions running on a factory. Runs as the controller owner."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_host import ROOT, rpc

SCRIPTS = Path(__file__).resolve().parent
CURRENT = Path("/srv/millwright/platform/current")
FILES = ("scripts/console_host.py", "scripts/console_view.py", "scripts/console_ask.py", "scripts/console_agent.py",
         "scripts/console_update.py", "scripts/factory_host.py", "scripts/login_host.py", "examples/product/mcp_stdio.py")
AGENTS = {"claude": ("claude", "auth", "status"), "codex": ("codex", "login", "status")}
SESSIONS = {"observe": ("factory", "console_view.py"), "converse": ("ask", "console_ask.py"),
            **{agent + "_session": (agent, "console_agent.py", agent) for agent in AGENTS}}
PATH = "/usr/local/bin:/usr/bin:/bin"
UNIT = "millwright-console.service"
FRESH = 180
PROOF_AGE = 7 * 86400


def expect(condition, reason):
    if not condition:
        raise ValueError(reason)


def release():
    """One digest for the programs an approval covers."""
    return hashlib.sha256(b"".join((ROOT / name).read_bytes() for name in FILES)).hexdigest()


def home():
    path = Path.home() / ".config/millwright-console"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    s = path.lstat()
    expect(path.is_dir() and not path.is_symlink() and s.st_uid == os.getuid() and not s.st_mode & 0o077, "unsafe_home")
    return path


def load(name, default=None):
    path = home() / name
    return json.loads(path.read_bytes()) if path.is_file() else default


def store(name, value):
    path = home() / (name + ".new")
    path.write_text(json.dumps(value, sort_keys=True))
    path.replace(home() / name)


def rex(*args, timeout=15):
    """A missing or unresponsive Rex is a failed call. It must never prevent a withdrawal."""
    try:
        return subprocess.run(["rex", "--autostart=false", *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(args, 124, "", "")


def options(raw):
    direct = {agent + "_session" for agent in AGENTS}
    expect(isinstance(raw, dict) and {"observe", "converse"} <= set(raw) <= {"observe", "converse"} | direct
           and all(type(raw[key]) is bool for key in set(raw) - {"converse"}) and raw["converse"] in ("", "claude")
           and any(raw.values()), "invalid_console")
    return {key: value for key, value in raw.items() if value or key not in direct}


def selected(config):
    return [key for key in SESSIONS if config.get(key)]


def split(config):
    """Store direct sessions apart, so release 1.37 can still read the rest after a rollback."""
    base = {key: config[key] for key in ("observe", "converse")}
    return dict(options=base if any(base.values()) else None, direct=[key for key in config if key not in base])


def merge(saved):
    return dict(saved["options"] or dict(observe=False, converse=""), **dict.fromkeys(saved.get("direct", ()), True))


def installed():
    saved = load("console.json")
    return merge(saved) if saved else None


def scope(agent, part="session"):
    return f"millwright-{agent}-{part}.scope"


def state(agent, part="session"):
    """What systemd reports for the agent's own processes. No answer is not evidence that they ended."""
    if not shutil.which("systemctl"):
        return "inactive"
    try:
        shown = subprocess.run(["systemctl", "--user", "show", "-p", "ActiveState", "--value", scope(agent, part)],
                               capture_output=True, text=True, timeout=15)
        return shown.stdout.strip() if shown.returncode == 0 else "unknown"
    except subprocess.SubprocessError:
        return "unknown"


def stop(agent):
    """Stop the agent, its updater and every process they left. Return whether that is confirmed."""
    for part in ("update", "session"):
        if state(agent, part) not in ("inactive", "failed"):
            try:
                subprocess.run(["systemctl", "--user", "stop", scope(agent, part)], capture_output=True, timeout=30)
            except subprocess.SubprocessError:
                pass
    return all(state(agent, part) in ("inactive", "failed") for part in ("update", "session"))


def hold(key, wait=0):
    """The running program holds this lock and records its process. A Rex session can outlive its program."""
    lock = (home() / (key + ".lock")).open("a+")
    claimed = False
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.05)
        if wait:
            lock.truncate(0)
            lock.write(str(os.getpid()))
            lock.flush()
        claimed = True
        return lock
    finally:
        if not claimed:
            lock.close()


def exclusive(key):
    """Use as a context manager for exactly one invocation of a console program."""
    lock = hold(key, 2)
    expect(lock, "already_running")
    return lock


def running(key):
    lock = hold(key)
    if lock:
        lock.close()
    return lock is None


def existing():
    """The sessions Rex has, or None if it did not answer. A failed call is not evidence that one is gone."""
    shown = rex("ls", "--json")
    return {s["session_id"] for s in json.loads(shown.stdout)["sessions"]} if shown.returncode == 0 else None


def end(key, made):
    """End one session and its program. Withdrawal must stop the program even if Rex does not answer."""
    # Labels are not unique in Rex. Only end sessions created and recorded here.
    if made and made["session"] in (existing() or ()):
        rex("kill", made["session"])
    for sign in (None, signal.SIGTERM, signal.SIGKILL):
        if sign and running(key):
            try:
                os.kill(int((home() / (key + ".lock")).read_text()), sign)
            except ProcessLookupError:
                pass
        for _ in range(20):
            if not running(key):
                expect(SESSIONS[key][0] not in AGENTS or stop(SESSIONS[key][0]), "session_not_ended")
                return
            time.sleep(0.1)
    raise ValueError("session_not_ended")


def ensure(config):
    """Replace a session whose program has ended, such as after a server restart."""
    sessions, known = load("sessions.json", {}), existing()
    if known is None:
        return sessions
    for key in selected(config):
        if running(key) and sessions.get(key, {}).get("session") in known:
            continue
        end(key, sessions.pop(key, None))
        label, script, *args = SESSIONS[key]
        root = CURRENT / "scripts" if CURRENT.exists() else SCRIPTS
        environment = [f"--env={name}={os.environ[name]}" for name in ("MW_HOME",) if name in os.environ]
        made = rex("new", label, "--shell=none", "--json", *environment, "--", sys.executable, "-IB", str(root / script),
                   *args)
        expect(made.returncode == 0, "session_not_created")
        made = json.loads(made.stdout)
        sessions[key] = dict(session=made["session_id"], block=made["initial_windows"][0]["block_ids"][0])
        store("sessions.json", sessions)
        for _ in range(50):
            if running(key):
                break
            time.sleep(0.1)
    return sessions


def retire(agents):
    """End direct sessions for good. The release now active cannot end them, or show that they are running."""
    while agents:
        for agent in list(agents):
            try:
                end(agent + "_session", load("sessions.json", {}).get(agent + "_session"))
                agents.remove(agent)
            except (ValueError, OSError):
                pass  # Its own program also notices the older release and ends the agent.
        if agents:
            time.sleep(2)


def keep():
    """Run by the user service. Restart after an upgrade so the sessions use the active release."""
    with exclusive("keeper"):
        _keep()


def _keep():
    # The service retries. Forgetting a session before Rex answers would leave it behind.
    saved = load("sessions.json", {})
    expect(not saved or existing() is not None, "rex_unavailable")
    # A selected direct session holds the operator's conversation, so a restart leaves it open.
    direct = {key: saved[key] for key in selected(installed() or {}) if key in saved and SESSIONS[key][0] in AGENTS}
    for key in SESSIONS:
        if key not in direct:
            end(key, saved.get(key))
    store("sessions.json", direct)
    while (config := installed()) and (not CURRENT.exists() or CURRENT.resolve() == ROOT):
        try:
            ensure(options(config))
        except (ValueError, OSError, subprocess.SubprocessError):
            pass  # Restarting here would end a healthy session. Readiness reports what is missing.
        time.sleep(10)
    if CURRENT.exists() and not (CURRENT / "scripts/console_agent.py").exists():
        retire(list(AGENTS))


def screen(key):
    # An operator can focus another pane or tab in the same session. Read the one this program owns.
    made = load("sessions.json", {}).get(key)
    shown = rex("capture", "-b", made["block"], "--trim") if made else None
    return shown.stdout if shown and shown.returncode == 0 else ""


def verdict(ok, reason):
    return dict(ok=ok, reason="observed" if ok else reason)


def observed(controller):
    """Read what an attached operator would see. A process or session alone is not evidence of a view."""
    from console_view import BEACON
    # Only the start of the screen counts. A ticket title further down can hold the same words.
    match = re.match(BEACON, screen("observe"))
    if not match:
        return dict(ok=False, reason="view_missing")
    if match[1] != controller[:8]:
        return dict(ok=False, reason="wrong_controller")
    return verdict(0 <= time.time() - int(match[2]) <= FRESH, "view_stale")


def login(agent, controller):
    cli = ROOT / "bin/millwright"
    p = subprocess.run([sys.executable, "-IB", SCRIPTS / "login_host.py", "check", agent, controller, cli,
                        os.environ["MW_HOME"]], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    state, volume = p.stdout.split() if p.returncode == 0 else ("unknown", "")
    return state, volume


def conversed(agent, controller):
    if login(agent, controller)[0] != "stored":
        return dict(ok=False, reason="agent_login_required")
    if not running("converse") or load("sessions.json", {}).get("converse", {}).get("session") not in (existing() or ()):
        return dict(ok=False, reason="session_missing")
    proof = load("proof.json", {})
    if any(proof.get(k) != v for k, v in dict(agent=agent, controller=controller, release=release()).items()):
        return dict(ok=False, reason="conversation_unverified")
    return dict(verdict(0 <= time.time() - proof["at"] <= PROOF_AGE, "conversation_unverified"), last_test=proof["at"])


def direct(agent):
    """The agent is running in its session and reports its own sign-in on this host. This asks the model nothing."""
    key = agent + "_session"
    if not running(key) or load("sessions.json", {}).get(key, {}).get("session") not in (existing() or ()):
        return dict(ok=False, reason=key + "_missing")
    if state(agent) != "active":
        return dict(ok=False, reason=key + "_closed")
    try:
        p = subprocess.run(AGENTS[agent], stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
                           env=dict(os.environ, PATH=PATH))
    except (OSError, subprocess.SubprocessError):
        return dict(ok=False, reason=key + "_unverified")
    return verdict(p.returncode == 0, key + "_sign_in")


def status(raw, controller, complete=True):
    """An operator on an earlier release asks only about the parts it knows, which is not a complete choice."""
    config, current = options(raw), installed() or {}
    if complete and current != config:
        return {key: dict(ok=False, reason="not_installed") for key in selected(config)}
    checks = dict(observe=lambda: observed(controller), converse=lambda: conversed(config["converse"], controller),
                  **{agent + "_session": lambda agent=agent: direct(agent) for agent in AGENTS})
    return {key: checks[key]() if current.get(key) == config[key] else dict(ok=False, reason="not_installed")
            for key in selected(config)}


def unit():
    folder = Path.home() / ".config/systemd/user"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder / UNIT


def systemctl(*args):
    p = subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=45)
    expect(p.returncode == 0, "user_service_failed")


def operate(payload):
    """Apply one approved change. The operator compares these states with its proposal."""
    controller = rpc("status")["instance"]["uuid"]
    expect(controller == payload["instance"], "changed instance")
    mode = payload["mode"]
    if mode == "disable":
        if unit().exists():
            systemctl("disable", "--now", UNIT)
            unit().unlink()
            systemctl("daemon-reload")
        # A session can still be starting. Its program checks this mark before it opens an agent.
        if record := load("console.json"):
            store("console.json", dict(record, closing=True))
        saved = load("sessions.json", {})
        answered = existing() is not None
        remaining = []
        for key in SESSIONS:
            try:
                end(key, saved.get(key))
            except ValueError:
                remaining.append(key)
        expect(not remaining, "session_not_ended")  # Keep the records, so this can be repeated.
        for name in ("sessions.json", "console.json", "proof.json", "talk.json"):
            (home() / name).unlink(missing_ok=True)
        return dict(state="disabled", rex=answered, ended=list(SESSIONS))
    config = options(payload["options"])
    if payload["release"] != release():
        return dict(state="release_mismatch")
    if mode == "check":
        expect(config["converse"] and installed() == config, "not_installed")
        if login(config["converse"], controller)[0] != "stored":
            return dict(state="login_required")
        import console_ask
        # A failed test withdraws an earlier success.
        (home() / "proof.json").unlink(missing_ok=True)
        try:
            proof = console_ask.prove(config["converse"], controller)
        except (ValueError, OSError, subprocess.SubprocessError):
            return dict(state="check_failed")
        store("proof.json", dict(proof, release=release()))
        return dict(state="verified", console=status(config, controller))
    expect(mode == "apply", "unsupported operation")
    if rex("whoami", "--json").returncode:
        return dict(state="rex_unavailable")
    store("console.json", dict(split(config), controller=controller))
    unit().write_text(f"""[Unit]
Description=Millwright operator sessions
After=rex.service
PartOf=rex.service
StartLimitIntervalSec=0
[Service]
Environment=MW_HOME={os.environ['MW_HOME']}
Environment=PATH={PATH}
ExecStart=/usr/bin/python3 -IB {CURRENT}/scripts/console_host.py
Restart=always
RestartSec=5
UMask=0077
[Install]
WantedBy=default.target rex.service
""")
    systemctl("daemon-reload")
    systemctl("enable", UNIT)
    systemctl("restart", UNIT)
    # The first view needs a session, a program start and one status read.
    for _ in range(20):
        current = status(config, controller)
        if all(row["ok"] or row["reason"] in ("agent_login_required", "conversation_unverified")
               or row["reason"].endswith("_sign_in") for row in current.values()):
            break
        time.sleep(1)
    return dict(state="installed", console=current)


if __name__ == "__main__":
    os.umask(0o077)
    keep()
