"""Independent executors. No Docker socket, host credentials or writable volume in workloads."""

import ast
import base64
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

from core import Error, canonical, digest, require, uid

PYTHON = "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
RUNTIME = [
    "--pull=never",
    "--network=none",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--user=65534:65534",
    "--pids-limit=64",
    "--memory=512m",
    "--cpus=1",
    "--read-only",
    "--tmpfs=/tmp:size=196m,mode=1777,nosuid,nodev",
    "--log-driver=none",
    "--init",
    "--env=HOME=/tmp",
    "--env=PORT=8025",
    "--env=HOST=127.0.0.1",
    "--env=PYTHONDONTWRITEBYTECODE=1",
    "--env=PYTHONHASHSEED=0",
]
ROOT = Path(__file__).resolve().parent
SECRET = re.compile(
    rb"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----|(?:AKIA[A-Z0-9]{16}|ghp_[A-Za-z0-9]{32,}|sk-(?:proj-)?[a-zA-Z0-9_-]{32,})"
)
PRIVATE = re.compile(r"(^|/)(\.env(?:\..*)?|\.git|\.npmrc|\.netrc|id_rsa|[^/]+\.(?:pem|p12|key))($|/)", re.I)


def cmd(*args, stdin=b"", timeout=60, env=None, check=True):
    # Avoid buffering unbounded candidate output in the controller.
    with tempfile.TemporaryFile() as log:
        try:
            result = subprocess.run(
                args, input=stdin, stdout=log, stderr=subprocess.STDOUT, env=env, timeout=timeout
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Error("executor_unavailable", str(args[0]) + " " + type(e).__name__) from e
        size = log.tell()
        log.seek(0)
        data = log.read(1024 * 1024)
        require(size <= len(data), "excess_output", str(size))
        data = SECRET.sub(b"[redacted]", data).decode(errors="replace")
        if check:
            require(result.returncode == 0, "executor_failed", data[-1200:])
        return result.returncode, data


def tar(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tf:
        for name, (mode, data) in sorted(files.items()):
            p = PurePosixPath(name)
            require(not p.is_absolute() and ".." not in p.parts and str(p) == name, "artifact_path")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))
    return output.getvalue()


def scan(files, policy):
    findings, inventory, imports, components = [], {}, {}, []
    for name, (_, data) in files.items():

        def problem(rule, detail, line=1):
            findings.append(
                dict(
                    rule=rule,
                    severity="blocking",
                    path=name,
                    line=line,
                    expected="absent",
                    observed=str(detail)[:140],
                    rerun="check.run",
                )
            )

        if SECRET.search(data) or PRIVATE.search(name):
            problem("credentials", "private material")
            continue
        if len(data) > policy.get("max_file_bytes", 8 * 1024 * 1024):
            problem("size", len(data))
        if b"\0" not in data:
            for i, line in enumerate(data.splitlines(), 1):
                if line.startswith((b"<<<<<<< ", b">>>>>>> ")):
                    problem("conflict", "unresolved marker", i)
                if name.endswith((".py", ".rs", ".js")) and line.rstrip() != line:
                    problem("format", "trailing whitespace", i)
        if name.endswith(".py"):
            try:
                tree = ast.parse(data, name)
                compile(tree, name, "exec")
            except (SyntaxError, ValueError, UnicodeError) as e:
                problem("syntax", str(e), getattr(e, "lineno", 1))
                continue
            imports[name] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports[name].extend(a.name for a in node.names)
                if isinstance(node, ast.ImportFrom):
                    imports[name].append(node.module or "")
                if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Constant):
                    annotation = getattr(node.annotation, "id", None)
                    if (
                        annotation in ("bool", "str", "int", "float", "bytes")
                        and type(node.value.value).__name__ != annotation
                    ):
                        problem("type", "annotated assignment differs from literal", node.lineno)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    types = {"str": str, "int": int, "bool": bool, "float": float}
                    expected = types.get(getattr(node.returns, "id", ""))
                    for stmt in node.body:
                        if (
                            expected
                            and isinstance(stmt, ast.Return)
                            and isinstance(stmt.value, ast.Constant)
                            and type(stmt.value.value) is not expected
                        ):
                            problem("type", "literal return contradicts annotation", stmt.lineno)
            for prefix, forbidden in policy.get("forbidden_imports", {}).items():
                if name.startswith(prefix) and any(
                    x == rule or x.startswith(rule + ".") for x in imports[name] for rule in forbidden
                ):
                    problem("architecture", "forbidden dependency")
        if name.endswith(
            ("package-lock.json", "package.json", "Cargo.lock", "requirements.txt", "pyproject.toml")
        ):
            inventory[name] = digest(data)

            def component(package, version, license_id=None, checksum=None):
                identity = package + "@" + str(version)
                expected = policy.get("dependency_pins", {}).get(package)
                components.append(
                    dict(package=package, version=version, license=license_id, path=name, checksum=checksum)
                )
                if package in policy.get("banned_packages", []) or identity in policy.get("advisories", []):
                    problem("dependency", identity)
                if expected and (
                    version != expected["version"] or expected.get("checksum", checksum) != checksum
                ):
                    problem("dependency_pin", identity)
                if license_id in policy.get("banned_licenses", []) or (
                    policy.get("allowed_licenses") and license_id not in policy["allowed_licenses"]
                ):
                    problem("license", identity)

            try:
                if name.endswith("package-lock.json"):
                    meta = json.loads(data)
                    if "packages" not in meta:
                        problem("manifest", "lockfile v2+ required")
                    for pkg, info in meta.get("packages", {}).items():
                        if pkg:
                            component(
                                info.get("name", pkg.split("node_modules/")[-1]),
                                info["version"],
                                info.get("license"),
                                info.get("integrity"),
                            )
                elif name.endswith("Cargo.lock"):
                    import tomllib

                    for item in tomllib.loads(data.decode())["package"]:
                        if "source" in item:
                            label = policy.get("license_inventory", {}).get(
                                item["name"] + "@" + item["version"]
                            )
                            component(item["name"], item["version"], label, item.get("checksum"))
                elif name.endswith("requirements.txt"):
                    for entry in data.decode().splitlines():
                        item = entry.split("#")[0].strip()
                        if not item:
                            continue
                        package, sep, version = item.partition("==")
                        if sep:
                            version = version.split()[0]
                            label = policy.get("license_inventory", {}).get(package + "@" + version)
                            component(package, version, label)
                        elif policy.get("exact_dependencies"):
                            problem("dependency_pin", package)
            except (ValueError, AttributeError, TypeError, IndexError, KeyError):
                problem("manifest", "invalid dependency metadata")
    return {
        "findings": findings,
        "inventory": inventory,
        "components": components,
        "imports": imports,
        "files": len(files),
    }


def image(policy):
    value = policy.get("image", PYTHON)
    require(
        re.fullmatch(r"[a-z0-9./:_-]+@sha256:[a-f0-9]{64}", value) and not value.startswith("-"),
        "untrusted_image",
        "pin a preinstalled Docker image digest",
    )
    return value


def remove(name):
    if name:
        require(re.fullmatch(r"mw-[a-f0-9]+", name), "invalid_environment")
        cmd("docker", "rm", "-f", name, check=False)
        require(
            name not in cmd("docker", "ps", "-a", "--format", "{{.Names}}")[1].splitlines(),
            "quarantine",
            name,
        )


def launch(artifact, policy, command, cwd, persistent=False, name=None, runtime_id=""):
    name = name or "mw-" + uid()
    require(re.fullmatch("[a-zA-Z0-9_.-]+", cwd) and cwd != "..", "invalid_directory")
    require(
        isinstance(command, list) and command and all(isinstance(a, str) for a in command), "missing_executor"
    )
    args = ["docker", "run", "--name", name, "--label", "millwright=" + runtime_id, *RUNTIME]
    # Immutable content-addressed archive is the only input mount. Scratch is fresh per run.
    args += [
        "--mount",
        "type=bind,src=" + str(artifact) + ",dst=/input.tar,readonly",
        "--entrypoint",
        "/bin/sh",
    ]
    if persistent:
        args.append("-d")
    args += [
        image(policy),
        "-ec",
        'mkdir /tmp/app && cd /tmp/app && tar xf /input.tar && cd "$1" && shift && exec "$@"',
        "millwright",
        cwd,
        *command,
    ]
    return cmd(*args, timeout=min(300, policy.get("timeout", 90)), check=persistent)


def test_command(artifact, policy, spec):
    start = time.monotonic()
    name = "mw-" + uid()
    argv = spec["argv"]
    try:
        rc, text = launch(artifact, policy, argv, spec.get("cwd", "."), name=name)
    finally:
        remove(name)
    expected = spec.get("cases", [])
    missing = [case for case in expected if case not in text]
    count = re.findall(r"^Ran (\d+) tests? in ", text, re.M)
    actual = int(count[-1]) if count else None
    enough = (
        actual is not None and actual >= spec["minimum"] and text.rstrip().endswith("OK")
        if "minimum" in spec
        else bool(expected)
    )
    state = (
        "unavailable"
        if rc in (125, 126, 127)
        else "failed"
        if rc
        else "skipped"
        if "skipped=" in text
        else "inconclusive"
        if missing or not enough
        else "passed"
    )
    return dict(
        rule=spec["id"],
        argv=argv,
        expected=expected,
        observed=actual,
        missing=missing,
        state=state,
        rc=rc,
        elapsed=time.monotonic() - start,
        log=text,
    )


FETCH = """
import http.client,json,sys,time,base64
for n in range(25):
    try:
        c=http.client.HTTPConnection('127.0.0.1',8025,timeout=2)
        c.request('GET',sys.argv[1])
        r=c.getresponse()
        print(json.dumps({'status':r.status,'content':base64.b64encode(r.read(512*1024)).decode()}))
        break
    except OSError:
        if n==24:raise
        time.sleep(.08)
"""


def response(name, path):
    require(path.startswith("/") and not path.startswith("//"), "invalid_path")
    _, value = cmd("docker", "exec", name, "/usr/local/bin/python3", "-ISc", FETCH, path, timeout=10)
    return json.loads(value)


def readback(name, release):
    data = json.loads(cmd("docker", "inspect", "--type=container", name)[1])[0]
    require(
        data["Config"]["Labels"].get("millwright") == release
        and data["State"]["Running"]
        and data["HostConfig"]["NetworkMode"] == "none",
        "target_mismatch",
    )
    require(response(name, "/")["status"] == 200, "unhealthy_target")
    return data["Id"]


def browser(name, history, design, expected_script, scenario):
    def served(path):
        reply = response(name, path)
        require(reply["status"] == 200, "missing_asset", path)
        return base64.b64decode(reply["content"]).decode()

    script = served("/millwright.js")
    require(digest(script.encode()) == expected_script, "asset_digest")
    payload = dict(
        html=served("/"), script=script, history=history, design=design, container=name, scenario=scenario
    )
    env = {
        k: os.environ[k] for k in ("HOME", "PATH", "PLAYWRIGHT_BROWSERS_PATH", "TMPDIR") if k in os.environ
    }
    _, result = cmd("node", ROOT / "delivery_ui.js", env=env, stdin=canonical(payload).encode(), timeout=35)
    return json.loads(result)


def integrated(artifact, policy, ticket, history, expected_script):
    name = "mw-" + uid()
    try:
        launch(artifact, policy, ["python3", "server.py"], "app", True, name, name)
        readback(name, name)
        scenario = ticket.get("scenario", "basic")
        require(scenario in ("basic", "checkout", "waitlist"), "unknown_scenario")
        runner = "mw-" + uid()
        try:
            rc, log = cmd(
                "docker",
                "run",
                "-i",
                "--name",
                runner,
                *RUNTIME[:1],
                "--network=container:" + name,
                *RUNTIME[2:],
                PYTHON,
                "python3",
                "-IS",
                "-",
                "http://127.0.0.1:8025",
                scenario,
                stdin=(ROOT / "economy_verify.py").read_bytes(),
                check=False,
            )
        finally:
            remove(runner)
        require(rc == 0, "journey_failed", log[-1200:])
        return {
            "scenario": scenario,
            "driver": log[-1200:],
            "ui": browser(name, history, ticket.get("design"), expected_script, scenario),
        }
    finally:
        remove(name)
