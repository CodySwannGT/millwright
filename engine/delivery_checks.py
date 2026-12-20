"""Independent executors. No Docker socket, host credentials or writable volume in workloads."""

import ast
import base64
import functools
import io
import json
import os
import re
import shutil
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


def private_docker():
    """Pin trusted child processes to the controller's local engine."""
    endpoint = subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{ .Endpoints.docker.Host }}"],
        text=True,
        timeout=10,
    ).strip()
    require(endpoint.startswith("unix:///"), "private_docker_required")
    return endpoint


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


def input_directory(name):
    require(re.fullmatch(r"mw-[a-f0-9]+", name), "invalid_environment")
    return Path(os.environ.get("MW_HOME") or tempfile.gettempdir()).resolve() / (".input-" + name)


def remove(name):
    if name:
        directory = input_directory(name)
        cmd("docker", "rm", "-f", name, check=False)
        require(
            name not in cmd("docker", "ps", "-a", "--format", "{{.Names}}")[1].splitlines(),
            "quarantine",
            name,
        )
        if directory.exists():
            require(not directory.is_symlink() and directory.stat().st_uid == os.getuid(), "invalid_environment")
            (directory / "input.tar").unlink(missing_ok=True)
            directory.rmdir()


def launch(artifact, policy, command, cwd, persistent=False, name=None, runtime_id="", stdin=b""):
    name = name or "mw-" + uid()
    require(re.fullmatch("[a-zA-Z0-9_.-]+", cwd) and cwd != "..", "invalid_directory")
    require(
        isinstance(command, list) and command and all(isinstance(a, str) for a in command), "missing_executor"
    )
    runtime = RUNTIME
    if not persistent and {"check_memory_mib", "check_scratch_mib", "check_scratch_exec"} & policy.keys():
        from delivery_inputs import limits

        _, memory, scratch = limits(policy)
        runtime = [arg for arg in RUNTIME if not arg.startswith(("--memory=", "--tmpfs=/tmp:"))]
        access = "exec" if policy.get("check_scratch_exec") else "noexec"
        runtime += [f"--memory={memory}m", f"--memory-swap={memory}m",
                    f"--tmpfs=/tmp:size={scratch}m,mode=1777,nosuid,nodev,{access}"]
    args = ["docker", "run", "--name", name, "--label", "millwright=" + runtime_id, *runtime]
    args += ["--entrypoint", "/bin/sh"]
    if stdin:
        args.append("-i")
    if persistent:
        args.append("-d")
    payload = [
        image(policy),
        "-ec",
        'mkdir /tmp/app && cd /tmp/app && tar xf /input.tar && cd "$1" && shift && exec "$@"',
        "millwright",
        cwd,
        *command,
    ]
    # Linux preserves host UID and mode across bind mounts. Give the non-root
    # workload a readable copy inside a private directory. Never chmod the store.
    # Detached containers still need their input during independent readback.
    directory = input_directory(name)
    directory.mkdir(mode=0o700)
    mounted = directory / "input.tar"
    shutil.copyfile(artifact, mounted)
    mounted.chmod(0o444)
    args += ["--mount", f"type=bind,src={mounted},dst=/input.tar,readonly"]
    return cmd(*args, *payload, stdin=stdin, timeout=min(300, policy.get("timeout", 90)), check=persistent)


# Run the registered Python check with the system stdlib imported first.
# The controller owns this driver and supplies the check, case names and mode.
# Ordinary stdout, including a fabricated "Ran ... OK", never confers credit.
DRIVER = r"""
import ast, builtins, json, os, sys
def run():
    marker, mode, program, isolated = sys.argv[1:5]
    sys.argv = ["-c", *sys.argv[5:]]
    if not int(isolated):
        sys.path.insert(0, os.getcwd())
    passed, reported, printed = [], [], set()
    # Only unbound, direct calls in the registered program are observations.
    # Python still resolves local, imported and shadowed helpers normally.
    unbound = object()
    select_key, read_key = ("_mw_" + os.urandom(12).hex() for _ in range(2))
    observed = False
    def registered():
        caller = sys._getframe(2)
        return caller.f_globals is namespace and caller.f_code.co_filename == "<registered-check>"
    def record(name, result):
        nonlocal observed
        if not registered() or not observed:
            raise ValueError("report_case requires an observed condition")
        observed = False
        reported.append((name, result))
    def select(function):
        nonlocal observed
        if function is not unbound:
            return function
        observed = False
        return record
    def read(name, value):
        nonlocal observed
        if registered() and value is not vars(builtins).get(name, unbound):
            observed = True
        return value
    class Condition(ast.NodeTransformer):
        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load):
                return ast.Call(ast.Name(read_key, ast.Load()), [ast.Constant(node.id), node], [])
            return node
    # Count only assertions or local import probes actually reached by
    # the registered inline verifier. Ignore messages from imported code.
    seen = []
    def mark(kind):
        seen.append(kind)
    def emit(*values, **kwargs):
        builtins.print(*values, **kwargs)
        if registered() and values and isinstance(values[0], str):
            printed.add(values[0])
            if seen:
                passed.append(values[0])
    class Instrument(ast.NodeTransformer):
        def visit_Call(self, node):
            self.generic_visit(node)
            if (isinstance(node.func, ast.Name) and node.func.id == "report_case"
                    and len(node.args) == 2 and not node.keywords):
                node.func = ast.Call(ast.Name(select_key, ast.Load()), [node.func], [])
                node.args[1] = Condition().visit(node.args[1])
            return node
        def visit_Assert(self, node):
            if not any(isinstance(x, ast.Name) for x in ast.walk(node.test)):
                return node
            return [node, ast.parse("_verified('assert')").body[0]]
        def visit_Import(self, node):
            return [node, *[ast.parse("_local("+repr(alias.name)+")").body[0] for alias in node.names]]
        def visit_ImportFrom(self, node):
            return [node, ast.parse("_local("+repr(node.module)+")").body[0]]
    def local(name):
        source = getattr(sys.modules.get(name), "__file__", None)
        if source and os.path.realpath(source).startswith(os.getcwd()+os.sep):
            mark("import")
    tree = ast.fix_missing_locations(Instrument().visit(ast.parse(program)))
    namespace = dict(__name__="__main__", print=emit, _verified=mark, _local=local,
                     __builtins__=dict(vars(builtins), report_case=unbound))
    namespace.update({select_key: select, read_key: read})
    exec(compile(tree,"<registered-check>","exec"), namespace)
    if reported:
        if (any(type(k) is not str or not k.strip() or type(v) is not bool or k in printed for k, v in reported)
                or len(dict(reported)) != len(reported)):
            raise ValueError("invalid or ambiguous case result")
        rows = [[k, "passed" if v else "failed"] for k, v in reported]
    failed = any(not v for _, v in reported)
    if any(isinstance(n, ast.Assert) for n in ast.walk(tree)) and "assert" not in seen:
        sys.exit(int(failed))
    print("\n"+marker+json.dumps(dict(rows=rows, passed=passed) if reported else passed))
    if failed:
        sys.exit(1)
run()
"""


# Registered product cases must detect a changed slot or total respectively.
# The challenge driver uses the same return perturbations for arbitrary helpers.
PRODUCT_FAULTS = {
    "test_slot": ["app.booking.appointment", "slot", -1],
    "test_order": ["app.checkout.checkout", None, 2],
}


def observations(mode, payloads, rc):
    """Separate normal-arm observations from cases earning delivery credit."""
    empty = [], [], {}, None
    if not payloads or rc not in (0, 1):
        return empty
    first = json.loads(payloads[0])
    if mode == "inline" and len(payloads) == 1 and isinstance(first, list):
        # Legacy assert/print checks report successful case names only.
        return (first, [], {}, None) if not rc and all(isinstance(k, str) for k in first) else empty
    rows = first["rows"]
    results = dict(rows)
    if (len(rows) != len(results) or not all(isinstance(k, str) and k.strip() for k in results)
            or not set(results.values()) <= {"passed", "failed", "skipped", "error"}
            or bool(rc) != any(v in ("failed", "error") for v in results.values())):
        return empty
    if mode == "inline" and len(payloads) == 1:
        passed = first["passed"]
        if isinstance(passed, list) and all(isinstance(k, str) and k not in results for k in passed):
            return passed + [k for k, v in rows if v == "passed"], [], results, None
    if mode == "unittest":
        identity = first["digest"]
        if len(payloads) == 1 and (rc or "skipped" in results.values()):
            return [], [], results, identity
        if len(payloads) == 2 and not rc and set(results.values()) == {"passed"}:
            reports = json.loads(payloads[1])
            if isinstance(reports, list) and sorted(results) == sorted(r["case"] for r in reports):
                passed = [r["case"] for r in reports if r["outcome"] == "detected"
                          and type(r.get("hits")) is int and r["hits"] > 0]
                return passed, reports, results, identity
    return empty


def test_command(artifact, policy, spec):
    start = time.monotonic()
    name, marker = "mw-" + uid(), "mw-results-" + uid() + ":"
    argv = spec["argv"]
    command, mode = argv, None
    if argv and argv[0] in ("python3", "python"):
        if argv[1:] in (["-m", "unittest", "-v"], ["-m", "unittest"]):
            mode = "unittest"
            faults = PRODUCT_FAULTS if policy.get("product") and spec["id"] == "product" else {}
            command = [argv[0], "-IBc", (ROOT / "delivery_unittest.py").read_text(), marker,
                       canonical(faults), str(int("compare_paths" in spec))]
        elif len(argv) >= 3 and argv[1] in ("-c", "-ISc", "-Ic"):
            mode = "inline"
            flag = "-ISBc" if "S" in argv[1] else "-IBc"
            command = [argv[0], flag, DRIVER, marker, mode, argv[2],
                       str(int("I" in argv[1])), *argv[3:]]
    try:
        rc, text = launch(artifact, policy, command, spec.get("cwd", "."), name=name)
    finally:
        remove(name)
    expected = spec.get("cases", [])
    payloads = [line[len(marker):] for line in text.splitlines() if line.startswith(marker)]
    try:
        passed, controls, results, identity = observations(mode, payloads, rc)
    except (ValueError, KeyError, TypeError):
        passed, controls, results, identity = [], [], {}, None

    def established(case):
        if mode != "unittest":
            return case in passed
        matches = [r["case"] for r in controls if r["case"] == case or r["case"].endswith("." + case)]
        return bool(matches) and all(name in passed for name in matches)

    missing = [case for case in expected if not established(case)]
    actual = len(set(passed))
    enough = bool(expected or spec.get("minimum")) and actual >= max(1, spec.get("minimum", 1))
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
        adapter=mode or "unattested",
        expected=expected,
        observed=actual,
        passed_cases=passed,
        case_results=results,
        test_digest=identity,
        controls=controls,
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


def readback(name, release, artifact=None):
    data = json.loads(cmd("docker", "inspect", "--type=container", name)[1])[0]
    require(
        data["Config"]["Labels"].get("millwright") == release
        and data["State"]["Running"]
        and data["HostConfig"]["NetworkMode"] == "none",
        "target_mismatch",
    )
    require(response(name, "/")["status"] == 200, "unhealthy_target")
    if artifact:
        # Probe the installed files independently of the application's health
        # response. Only data outside the packaged source may change at runtime.
        probe = """
import hashlib, sys, tarfile
from pathlib import Path
archive = Path('/input.tar')
assert hashlib.sha256(archive.read_bytes()).hexdigest() == sys.argv[1]
with tarfile.open(archive) as tf:
    for item in tf:
        p = Path('/tmp/app') / item.name
        assert p.resolve() == p and p.is_file() and p.read_bytes() == tf.extractfile(item).read()
"""
        code, _ = cmd("docker", "exec", name, "/usr/local/bin/python3", "-ISc", probe, artifact, check=False)
        require(not code, "target_mismatch")
    return data["Id"]


@functools.lru_cache(maxsize=1)
def browser_identity():
    # Resolve from the installation, never the project or its node_modules.
    script = """
const path = require("node:path"), fs = require("node:fs");
const here = process.argv[1];
const resolve = module => require.resolve(module, {paths:[here]});
const pw = require(resolve("playwright"));
const chrome = pw.chromium.executablePath();
const inventory = require(path.join(path.dirname(resolve("playwright-core/package.json")), "browsers.json"));
console.log(JSON.stringify({node:process.version, playwright:require(resolve("playwright/package.json")).version,
  revisions:inventory.browsers.filter(r=>r.name.startsWith("chromium")),
  executable:chrome, modified:fs.existsSync(chrome)?fs.statSync(chrome).mtimeMs:null}));
"""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "PLAYWRIGHT_BROWSERS_PATH") if k in os.environ}
    return json.loads(cmd("node", "-e", script, str(ROOT), env=env)[1])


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
        readback(name, name, artifact.name)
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
