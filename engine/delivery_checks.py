"""Independent executors. No Docker socket, host credentials or writable volume in workloads."""

import ast
import base64
from collections import Counter
from contextlib import nullcontext
import functools
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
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
# "sk-" also ends the first half of task-list and desk-setup. Behind another letter it is no key when only ordinary words
# and numbers follow. The counts are bounds, so that a long row of such words costs little time.
_WORD = (rb"(?:[A-Z]?[a-z]{1,30}(?:[A-Z][a-z]{1,30}){0,6}[0-9]{0,8}|[A-Z]{1,30}[0-9]{0,8}|[0-9]{1,12}[a-z]{0,3}"
         rb"|[a-zA-Z]{1,2}[0-9]{1,2}[a-zA-Z]{1,2})")  # e2e, b2b, a11y, i18n
_WORDS = _WORD + rb"(?:[-_]{1,3}" + _WORD + rb"){0,60}[-_]{0,3}(?![a-zA-Z0-9_-])"
_GLUED = rb"sk-(?!" + _WORDS + rb")[a-zA-Z0-9_-]"
INSIDE_A_WORD = re.compile(_GLUED + rb"{20}")
SECRET = re.compile(
    rb"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----|AKIA[A-Z0-9]{16}|ghp_[A-Za-z0-9]{32,}"
    rb"|(?<![a-zA-Z0-9])sk-[a-zA-Z0-9_-]{32,}|" + _GLUED + rb"{32,}"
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


def cmd(*args, stdin=b"", timeout=60, env=None, check=True, diagnostics=None):
    # Structured trials accept only stdout as an answer. Keep one limit for both streams.
    errors = nullcontext(subprocess.STDOUT) if diagnostics is None else tempfile.TemporaryFile()
    with tempfile.TemporaryFile() as log, errors as err:
        try:
            result = subprocess.run(
                args, input=stdin, stdout=log, stderr=err, env=env, timeout=timeout
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Error("executor_unavailable", str(args[0]) + " " + type(e).__name__) from e
        size = log.seek(0, 2)
        extra = err.seek(0, 2) if diagnostics is not None else 0
        require(size + extra <= 1024 * 1024, "excess_output", str(size + extra))
        if extra:
            err.seek(0)
            diagnostics.update(bytes=extra, sha256=digest(err.read(extra)))
        log.seek(0)
        data = log.read(size)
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


# What somebody wrote long ago. Private material, size and what the owner's policy names stop a change however old they are.
OLD = {"conflict", "format", "manifest", "syntax", "type"}
UNREAD = {"manifest", "syntax"}  # Nobody can tell what else is wrong in such a file.
BROKEN = UNREAD | {"conflict"}  # Such a file cannot do its work. The rest of `OLD` is about how a line is written.
NAMED = ("advisories", "allowed_licenses", "banned_licenses", "banned_packages", "dependency_pins", "exact_dependencies")


def stops(files, findings, before, known, policy):
    """The findings that stop a change. `before` are the files it began with, and `known` is what was found in those.

    What was there already stays visible, but does not count. A line that moved is still the old one. A copy of it is new.
    A file that could not be read has to be right once somebody changes it.
    """
    @functools.cache
    def lines(now, path):
        return (files if now else before).get(path, (0, b""))[1].splitlines()

    def key(f, now=True):
        text = lines(now, f["path"])
        return f["path"], f["rule"], f["observed"], text[f["line"] - 1].strip() if 0 < f["line"] <= len(text) else b""

    @functools.cache
    def last(path):
        """The last line that changed in this file. What comes after it is still in its place."""
        a, b = lines(False, path), lines(True, path)
        same = lambda rows: next((n for n, (x, y) in enumerate(rows) if x != y), min(len(a), len(b)))
        return len(b) - min(same(zip(reversed(a), reversed(b))), min(len(a), len(b)) - same(zip(a, b)))

    def asked(f):
        """Whether the policy asks for something that nobody can tell about a file like this one."""
        if f["rule"] == "manifest":
            return any(policy.get(k) for k in NAMED)
        return any(names and f["path"].startswith(prefix) for prefix, names in policy.get("forbidden_imports", {}).items())

    left = Counter(key(f, False) for f in known if f["rule"] in OLD - UNREAD)
    old = {id(f) for f in findings if f["rule"] in UNREAD and not asked(f)
           and before.get(f["path"], (0, None))[1] == files[f["path"]][1]}
    # A copy can stand above the old line. So the lines that are still in their place are matched first.
    for f in sorted((f for f in findings if f["rule"] in OLD - UNREAD), key=lambda f: f["line"] <= last(f["path"])):
        if left[k := key(f)]:
            left[k] -= 1
            old.add(id(f))
    return [f for f in findings if id(f) not in old]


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


def docker_cli(endpoint):
    if endpoint is None:
        return ["docker"]
    require(endpoint.startswith("unix:///"), "private_docker_required")
    return ["docker", "--host", endpoint]


def container_exists(name, *, endpoint=None):
    # Docker filters by substring. Always compare the returned names exactly
    # and include stopped containers. An unavailable daemon must fail the check.
    require(re.fullmatch(r"mw-[a-f0-9]+", name), "invalid_environment")
    _, names = cmd(*docker_cli(endpoint), "ps", "-a", "--filter", "name=" + name, "--format", "{{.Names}}")
    return name in names.splitlines()


def remove(name, *, endpoint=None):
    if name:
        directory = input_directory(name)
        cmd(*docker_cli(endpoint), "rm", "-f", name, check=False)
        require(not container_exists(name, endpoint=endpoint), "quarantine", name)
        if directory.exists():
            require(not directory.is_symlink() and directory.stat().st_uid == os.getuid(), "invalid_environment")
            (directory / "input.tar").unlink(missing_ok=True)
            directory.rmdir()


def launch(artifact, policy, command, cwd, persistent=False, name=None, runtime_id="", stdin=b"", *,
           endpoint=None, deadline=None, guard=None, diagnostics=None, there=None):
    """Run one command in a closed container. `there` runs the same one on another machine."""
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
    args = [*docker_cli(endpoint), "run", "--name", name, "--label", "millwright=" + runtime_id, *runtime]
    args += ["--entrypoint", "/bin/sh"]
    if stdin:
        args.append("-i")
    if persistent:
        args.append("-d")
    # The runtime can emit diagnostics before startup. For JSON observations
    # establish the boundary before exec, then require the entire application stream.
    marker = "mw-application-" + uid() if stdin else ""
    announce = "echo " + marker + " && " if marker else ""
    payload = [
        image(policy),
        "-ec",
        'mkdir /tmp/app && cd /tmp/app && tar xf /input.tar && cd "$1" && shift && ' + announce + 'exec "$@"',
        "millwright",
        cwd,
        *command,
    ]
    if there:
        from delivery_inputs import limits

        require(not persistent and not stdin, "execution_requirements")
        _, memory, scratch = limits(policy)
        rc, late, output = there(image=payload[0], command=payload[1:], memory=memory, scratch=scratch,
                                 executable=bool(policy.get("check_scratch_exec")), swap=runtime is RUNTIME,
                                 seconds=min(300, policy.get("timeout", 90)))
        require(not late, "executor_unavailable", "docker TimeoutExpired")
        require(len(output) <= 1024 * 1024, "excess_output", str(len(output)))
        return rc, SECRET.sub(b"[redacted]", output).decode(errors="replace")
    # Linux preserves host UID and mode across bind mounts. Give the non-root
    # workload a readable copy inside a private directory. Never chmod the store.
    # Detached containers still need their input during independent readback.
    directory = input_directory(name)
    directory.mkdir(mode=0o700)
    mounted = directory / "input.tar"
    shutil.copyfile(artifact, mounted)
    mounted.chmod(0o444)
    args += ["--mount", f"type=bind,src={mounted},dst=/input.tar,readonly"]
    if guard:
        guard(digest(mounted.read_bytes()))
    timeout = min(300, policy.get("timeout", 90))
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        require(timeout > 0, "budget_exhausted")
    # Detached stdout is a container ID. A request on stdin expects a JSON
    # response, including when dispatched through an execution provider.
    # Ordinary test logs must keep both streams for skip and failure details.
    if (persistent or stdin) and diagnostics is None:
        diagnostics = {}
    rc, output = cmd(*args, *payload, stdin=stdin, timeout=timeout, check=persistent, diagnostics=diagnostics)
    if marker and rc == 0:
        require(output.count(marker) == 1 and marker + "\n" in output, "executor_unavailable")
        output = output.partition(marker + "\n")[2]
    return rc, output


def driver_digest():
    return digest([digest((ROOT / filename).read_bytes()) for filename in
                   ("delivery_checks.py", "delivery_inline.py", "delivery_unittest.py")])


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
    rows = first["rows"]
    results = dict(rows)
    if (len(rows) != len(results) or not all(isinstance(k, str) and k.strip() for k in results)
            or not set(results.values()) <= {"passed", "failed", "skipped", "error"}
            or bool(rc) != any(v in ("failed", "error") for v in results.values())):
        return empty
    if mode == "inline" and len(payloads) == 1 + int(first["replay"]):
        passed = first["passed"]
        if len(payloads) == 2:
            trial = json.loads(payloads[1])
            if trial["hits"]:
                # A command-level assertion cannot stand in for individual named cases.
                if not trial.get("rejected"):
                    passed = []
                if not set(results) <= set(trial.get("failed", [])):
                    return [], [], results, None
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


def adapter(argv):
    """How the cases of this command are seen. None when they cannot be."""
    if argv and argv[0] in ("python3", "python"):
        if argv[1:] in (["-m", "unittest", "-v"], ["-m", "unittest"]):
            return "unittest"
        if len(argv) >= 3 and argv[1] in ("-c", "-ISc", "-Ic"):
            return "inline"
    return None


def test_command(artifact, policy, spec, *, executor=None):
    start = time.monotonic()
    name, marker = "mw-" + uid(), "mw-results-" + uid() + ":"
    argv = spec["argv"]
    command, mode = argv, adapter(argv)
    if mode == "unittest":
        faults = PRODUCT_FAULTS if policy.get("product") and spec["id"] == "product" else {}
        command = [argv[0], "-IBc", (ROOT / "delivery_unittest.py").read_text(), marker,
                   canonical(faults), str(int("compare_paths" in spec))]
    elif mode == "inline":
        flag = "-ISBc" if "S" in argv[1] else "-IBc"
        command = [argv[0], flag, (ROOT / "delivery_inline.py").read_text(), marker,
                   (ROOT / "delivery_unittest.py").read_text(), argv[2],
                   str(int("I" in argv[1])), *argv[3:]]
    import delivery_readiness
    command, token = delivery_readiness.wrap(artifact, policy, command, driver=bool(mode))
    if executor is not None:
        rc, text = executor(command, spec.get("cwd", "."))
    else:
        try:
            rc, text = launch(artifact, policy, command, spec.get("cwd", "."), name=name)
        finally:
            remove(name)
    text, preparation = delivery_readiness.unwrap(token, text)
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
        **preparation,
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
def fetch(path):
    for n in range(25):
        c=http.client.HTTPConnection('127.0.0.1',8025,timeout=2)
        try:
            c.request('GET',path)
            r=c.getresponse()
            return {'status':r.status,'content':base64.b64encode(r.read(512*1024)).decode()}
        except OSError:
            if n==24:raise
            time.sleep(.08)
        finally:
            c.close()
"""


def response(name, path):
    require(path.startswith("/") and not path.startswith("//"), "invalid_path")
    _, value = cmd("docker", "exec", name, "/usr/local/bin/python3", "-ISc",
                   FETCH + "print(json.dumps(fetch(sys.argv[1])))", path, timeout=10)
    return json.loads(value)


# Keep every observation fresh. Starting three separate interpreters per request
# can leave concurrent readers waiting past the live notes deadline.
READBACK = FETCH + """
import hashlib,tarfile
from pathlib import Path
def observe(path):
    try:
        return fetch(path)
    except (OSError, http.client.HTTPException):
        return {'status':None}

def installed(expected):
    try:
        archive = Path('/input.tar')
        if hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
            return False
        with tarfile.open(archive) as tf:
            for item in tf:
                p = Path('/tmp/app') / item.name
                if p.resolve() != p or not p.is_file() or p.read_bytes() != tf.extractfile(item).read():
                    return False
    except (OSError, tarfile.TarError, EOFError):
        return False
    return True

result = {'status':observe('/')['status']}
if result['status'] == 200:
    result['installed'] = not sys.argv[1] or installed(sys.argv[1])
    if result['installed'] and sys.argv[2] == 'script':
        result['script'] = observe('/millwright.js')
print(json.dumps(result))
"""


def readback(name, release, artifact=None, *, script=None):
    data = json.loads(cmd("docker", "inspect", "--type=container", name)[1])[0]
    require(
        data["Config"]["Labels"].get("millwright") == release
        and data["State"]["Running"]
        and data["HostConfig"]["NetworkMode"] == "none",
        "target_mismatch",
    )
    # Use the inspected instance. Verify the script against the manifest here,
    # independently of the application's reported status and installed files.
    code, raw = cmd("docker", "exec", data["Id"], "/usr/local/bin/python3", "-ISc", READBACK,
                    artifact or "", "script" if script is not None else "", timeout=10, check=False)
    require(not code, "executor_failed")
    result = json.loads(raw)
    require(result["status"] == 200, "unhealthy_target")
    require(result["installed"] is True, "target_mismatch")
    if script is not None:
        reply = result["script"]
        require(reply["status"] is not None, "unhealthy_target")
        require(reply["status"] == 200 and digest(base64.b64decode(reply["content"])) == script, "serving_version")
    return data["Id"]


def check_browser_pin():
    # Only the controller can choose an installed channel. Never accept a path from a ticket.
    value = os.environ.get("MW_CHECK_CHROME_SHA256")
    require(value is None or (sys.platform == "linux" and re.fullmatch(r"[a-f0-9]{64}", value)),
            "unsupported_check_browser")
    return value


def chrome_digest(path, device, inode, changed):
    # The inode and ctime can be identical across two different writes on a coarse
    # filesystem clock. Validate the bytes at every protected readback.
    with path.open("rb") as f:
        info = os.fstat(f.fileno())
        require((info.st_dev, info.st_ino, info.st_ctime_ns) == (device, inode, changed), "changed_check_browser")
        return hashlib.file_digest(f, "sha256").hexdigest()


def system_chrome(pin):
    # Playwright's Linux stable channel. Keep proof for this binary separate from bundled Chromium.
    path = Path("/opt/google/chrome/chrome")
    try:
        require(path.resolve(strict=True) == path and path.is_file() and os.access(path, os.X_OK),
                "untrusted_check_browser")
        before = path.stat()
        value = chrome_digest(path, before.st_dev, before.st_ino, before.st_ctime_ns)
        after = path.stat()
        require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns, "changed_check_browser")
        require(value == pin, "changed_check_browser")
        return dict(channel="chrome", executable=str(path), modified=before.st_mtime_ns // 1000000, sha256=value)
    except OSError as exc:
        raise Error("missing_check_browser") from exc


def browser_identity():
    pin = check_browser_pin()
    override = system_chrome(pin) if pin else {}
    return dict(playwright_identity(), ui=digest((ROOT / "delivery_ui.js").read_bytes()), **override)


@functools.lru_cache(maxsize=1)
def playwright_identity():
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
    runtime = browser_identity()
    payload = dict(
        html=served("/"), script=script, history=history, design=design, container=name, scenario=scenario,
        channel=runtime.get("channel", "")
    )
    env = {
        k: os.environ[k] for k in ("HOME", "PATH", "PLAYWRIGHT_BROWSERS_PATH", "TMPDIR") if k in os.environ
    }
    env["DOCKER_HOST"] = private_docker()
    _, result = cmd("node", ROOT / "delivery_ui.js", env=env, stdin=canonical(payload).encode(), timeout=35)
    require(runtime == browser_identity(), "changed_check_browser")
    return json.loads(result)


def integrated(artifact, policy, ticket, history, expected_script):
    name = "mw-" + uid()
    try:
        import delivery_readiness
        _, instance = launch(artifact, policy, ["python3", "server.py"], "app", True, name, name)
        readback(name, name, artifact.name)
        preparation = delivery_readiness.browser(name, instance.strip(), artifact, policy)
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
            **preparation,
            "scenario": scenario,
            "driver": log[-1200:],
            "ui": browser(name, history, ticket.get("design"), expected_script, scenario),
        }
    finally:
        remove(name)
