"""`millwright enroll` in Rust against `scripts/enroll.py`, which it ports (#234).

Each case builds one state (operator home, Git sources, controllers, a stand-in GitHub) at one
path, runs the same commands there with the script, rebuilds the state at the same path and runs
them in Rust. Output, exit status, every `gh`, `git` and `ssh` call (with what `ssh` was sent on
standard input) and the files left in the operator home must be identical. The host side,
`scripts/enroll_host.py`, is the same program for both; a stand-in `ssh` runs it on this machine.

The port reproduces CPython 3.14, so the script runs on it: MW_PYTHON314 names it, or python3
already is 3.14. Without one the test fails rather than compare with another version.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from helper import BIN, Factory, reproduced_python

EXE = Path(BIN).resolve()
INSTALL = EXE.parent.parent.parent if EXE.parent.parent.name == "target" else EXE.parent.parent
SCRIPT = INSTALL / "scripts/enroll.py"
DATES = dict(GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
             GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.org", GIT_COMMITTER_NAME="Test",
             GIT_COMMITTER_EMAIL="test@example.org")
# The controller stamps the intelligence commit with the time of the adoption.
VOLATILE = ("manifest_commit",)

FAKE_GH = r'''#!@PYTHON@ -I
import json, os, sys
world_path = os.environ["FAKE_GH_WORLD"]
world = json.loads(open(world_path).read())
argv = sys.argv[1:]
body = sys.stdin.buffer.read().decode() if "--input" in argv else None
endpoint = argv[argv.index("-H") + 2]
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps({"argv": argv, "body": body, "env": [os.environ.get(k) for k in
              ("GH_HOST", "GH_PROMPT_DISABLED", "GH_NO_UPDATE_NOTIFIER", "GH_DEBUG", "GH_FORCE_TTY", "NO_COLOR")]})
              + "\n")
reply = world.get(("POST " if body is not None else "") + endpoint)
if isinstance(reply, list):
    reply = reply.pop(0) if len(reply) > 1 else reply[0]
    open(world_path, "w").write(json.dumps(world))
if reply is None:
    reply = {"status": 404, "body": {"message": "Not Found"}}
if "raw" in reply:
    sys.stdout.buffer.write(reply["raw"].encode("latin1"))
else:
    head = "HTTP/2.0 %d Reply\r\n" % reply.get("status", 200)
    for k, v in reply.get("headers", {"X-Oauth-Scopes": "repo, read:org"}).items():
        head += "%s: %s\r\n" % (k, v)
    text = reply["text"] if "text" in reply else json.dumps(reply["body"])
    sys.stdout.buffer.write((head + "\r\n").encode("latin1") + text.encode())
sys.exit(reply.get("exit", int(reply.get("status", 200) >= 400)))
'''

# Git keeps no environment from the caller, so this wrapper's paths are written into it. It sends
# GitHub URLs to local bare repositories and logs every call.
FAKE_GIT = r'''#!@PYTHON@ -I
import json, os, sys
with open(@LOG@, "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ.items())}) + "\n")
argv = [@GITHUB@ + "/" + a[len("https://github.com/"):] if a.startswith("https://github.com/") else a
        for a in sys.argv[1:]]
if argv != sys.argv[1:]:
    os.environ["GIT_ALLOW_PROTOCOL"] = "file"
os.execv(@GIT@, [@GIT@, *argv])
'''

FAKE_SSH = r'''#!@PYTHON@ -I
import hashlib, json, subprocess, sys
data = sys.stdin.buffer.read()
with open(@LOG@, "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "stdin": [len(data), hashlib.sha256(data).hexdigest()]}) + "\n")
p = subprocess.run(["/bin/sh", "-c", sys.argv[-1]], input=data)
sys.exit(p.returncode)
'''

FAKE_PYTHON = r'''#!/bin/sh
printf '%s\n' "$*" >> @LOG@
exec @PYTHON@ "$@"
'''


def encode(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def repository(owner="Builder", name="Garden", rid=41, owner_id=10, **changes):
    account = dict(login=owner, id=owner_id, type="User")
    return dict(dict(name=name, full_name=f"{owner}/{name}", id=rid, private=True, visibility="private",
                     default_branch="trunk", owner=account, archived=False, disabled=False), **changes)


class Enroll(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        folder = reproduced_python()
        if folder is None:
            raise AssertionError("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        cls.python = str(Path(folder) / "python3")
        cls.git = shutil.which("git")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.p = self.tmp / "p"
        self.template = self.tmp / "template"
        self.world = {}

    # ---- the state ----

    def build(self, *, factory=True, local=False):
        """The state each case starts from, built at `self.p` and kept as the template."""
        p = self.p
        (p / "bin").mkdir(parents=True)
        for name, text in (("gh", FAKE_GH), ("git", FAKE_GIT), ("ssh", FAKE_SSH), ("python3", FAKE_PYTHON)):
            quoted = name in ("ssh", "git")
            log = str(p / f"{name}.log")
            text = (text.replace("@LOG@", json.dumps(log) if quoted else log)
                    .replace("@GITHUB@", json.dumps(str(p / "github"))).replace("@GIT@", json.dumps(self.git))
                    .replace("@PYTHON@", self.python))
            (p / "bin" / name).write_text(text)
            (p / "bin" / name).chmod(0o755)
        (p / "user").mkdir()
        (p / "operator").mkdir(mode=0o700)
        (p / "mwhome").mkdir(mode=0o700)
        self.web = self.source("web", {"name": "shop", "dependencies": {"tools": "*"}})
        self.tools = self.source("tools", {"name": "tools"})
        garden = self.source("garden-src", {"name": "garden"}, branch="trunk")
        (p / "github/Builder").mkdir(parents=True)
        self.git_in(p / "github/Builder", "clone", "-q", "--bare", str(garden), "Garden.git")
        if factory:
            self.factory("fab")
        if local:
            Factory(p / "home")
        return p

    def git_in(self, root, *args):
        env = dict(os.environ, **DATES)
        return subprocess.check_output([self.git, "-C", str(root), "-c", "core.hooksPath=/dev/null",
                                        "-c", "commit.gpgSign=false", *args], text=True, env=env).strip()

    def source(self, name, pkg, branch="main"):
        path = self.p / "repos" / name
        path.mkdir(parents=True)
        self.git_in(path, "init", "-q", "-b", branch)
        (path / "package.json").write_text(json.dumps(pkg))
        self.git_in(path, "add", "package.json")
        self.git_in(path, "commit", "-qm", "first")
        return path

    def factory(self, name, **changes):
        p = self.p
        ctl = Factory(p / "fhome")
        uuid = ctl("status")["instance"]["uuid"]
        (p / "prefix/current/bin").mkdir(parents=True)
        cli = p / "prefix/current/bin/millwright"
        cli.write_text(f'#!/bin/sh\nexec {EXE} "$@"\n')
        cli.chmod(0o755)
        config = dict(provider="ssh", host="fab", hostname="fab.example", home=str(p / "fhome"),
                      prefix=str(p / "prefix"), feed=str(p / "feed"), trust=str(p / "trust.pem"),
                      slots=1, agents=[], projects=[], routes=[], **changes)
        folder = p / "operator" / name
        folder.mkdir(mode=0o700)
        (folder / "factory.json").write_text(json.dumps(config))
        (folder / "deployment.json").write_text(json.dumps(dict(config=sha(encode(config)), name=name,
                                                                controller=uuid)))
        return folder

    def keep(self):
        """Keep the state built at `self.p` as the template for every run."""
        (self.p / "world.json").write_text(json.dumps(self.world))
        self.p.rename(self.template)

    # ---- one run ----

    def env(self, **extra):
        p = self.p
        env = dict(PATH=f"{p / 'bin'}:{Path(self.python).parent}:{os.environ['PATH']}", HOME=str(p / "user"),
                   MW_HOME=str(p / "mwhome"), MW_OPERATOR_HOME=str(p / "operator"),
                   FAKE_GH_WORLD=str(p / "world.json"), FAKE_GH_LOG=str(p / "gh.log"))
        env.update(extra)
        return env

    def call(self, engine, argv, env):
        if engine == "python":
            cmd = [self.python, "-I", "-B", str(SCRIPT), *argv]
        else:
            cmd = [BIN, "enroll", *argv]
        return subprocess.run(cmd, capture_output=True, env=env, timeout=600)

    def leftovers(self):
        p = self.p
        logs = {}
        for name in ("gh", "git", "ssh"):
            f = p / f"{name}.log"
            logs[name] = normalize(f.read_text()) if f.exists() else ""
        files = []
        operator = p / "operator"
        for f in sorted(operator.rglob("*")):
            st = f.lstat()
            files.append((str(f.relative_to(operator)), oct(st.st_mode & 0o7777), f.read_bytes() if f.is_file() else None))
        record = [f.name for f in p.glob("mwhome*") if f.name != "mwhome"]
        return logs, files, record

    def scenario(self, engine, steps, env):
        if self.p.exists():
            shutil.rmtree(self.p)
        shutil.copytree(self.template, self.p, symlinks=True)
        out = []
        for step in steps:
            argv = step(out) if callable(step) else step
            r = self.call(engine, [str(a) for a in argv], self.env(**env))
            out.append(r)
        logs, files, record = self.leftovers()
        python = (self.p / "python3.log").read_text() if (self.p / "python3.log").exists() else ""
        return out, logs, files, record, python

    def same(self, *steps, env=None, fallback=None):
        """Run the steps in both engines; each step is an argv or a function of the earlier results.
        Returns the script's results. `fallback` is the reason Rust hands the command to the script."""
        env = env or {}
        py = self.scenario("python", steps, env)
        rs = self.scenario("rust", steps, env)
        label = [s if not callable(s) else "approve" for s in steps]
        for a, b in zip(py[0], rs[0]):
            self.assertEqual(b.returncode, a.returncode, (label, a.stdout, b.stdout, a.stderr, b.stderr))
            self.assertEqual(normalize(b.stdout), normalize(a.stdout), label)
            if b"error:" in a.stderr and a.returncode == 2 and not a.stdout:
                # A usage error: the same usage line. The message may name the argument only in Python.
                self.assertEqual(b.stderr.split(b"millwright enroll: error:")[0],
                                 a.stderr.split(b"millwright enroll: error:")[0], label)
            else:
                self.assertEqual(b.stderr, a.stderr, label)
        if fallback:
            # Rust read before it handed over; only reads, and then the script's own calls.
            for name, log in py[1].items():
                self.assertTrue(rs[1][name].endswith(log), (label, name))
                self.assertNotIn('"POST', rs[1][name][:len(rs[1][name]) - len(log)], label)
        else:
            self.assertEqual(rs[1], py[1], label)
        self.assertEqual(rs[2], py[2], label)
        ran = "scripts/enroll.py" in rs[4]
        if fallback:
            self.assertTrue(ran, label)
            self.assertIn(fallback, (self.p / f"mwhome{FALLBACKS}").read_text() if (self.p / f"mwhome{FALLBACKS}").exists() else "", label)
        else:
            self.assertFalse(ran, (label, rs[4]))
        return [json.loads(r.stdout) if r.stdout.startswith(b"{") else r for r in py[0]]

    # ---- cases ----

    def test_arguments_help_and_usage(self):
        self.build(factory=False)
        self.keep()
        for argv in ([], ["-h"], ["--help"], ["x", "--help"], ["--local", "--factory", "f"],
                     ["--approve", "a", "--check"], ["--check", "--branch-rules", "-h"],
                     ["--issue-ownership", "bad"], ["--issue-ownership"], ["--issue-ownership=shared", "-h"],
                     ["a", "--local", "b"], ["--", "--local"], ["--bogus"], ["--approve-create"],
                     ["--loc"], ["-l"], ["a", "--", "b", "--", "c"], ["--workspace=", "-h"], ["--", "-h"]):
            with self.subTest(argv=argv):
                self.same(argv)
        for columns in ("1", "30", "43", "60", "79", "80", "120", "x"):
            with self.subTest(columns=columns):
                self.same(["--help"], env=dict(COLUMNS=columns))

    def test_refusals_before_any_effect(self):
        self.build()
        (self.p / "repos/web/sub").mkdir()
        (self.p / "assets.json").write_text('{"web": {"a.jsonl": "x"}}')
        (self.p / "dup.json").write_text('{"a": 1, "a": 2}')
        (self.p / "operator/fab/loose.ssh").write_text("Host fab\n")
        (self.p / "operator/fab/loose.ssh").chmod(0o666)
        self.keep()
        web, tools = str(self.template.parent / "p/repos/web"), str(self.template.parent / "p/repos/tools")
        cases = [
            [],
            ["--branch-rules", "a=b/c", "--local"], ["--branch-rules", "b/c"], ["--branch-rules", "a=/x"],
            ["--branch-rules", "a=b/c", "d=e/f"], ["--branch-rules", "..=b/c"],
            ["--approve-create", "x", web],
            ["--recover-references"], ["--recover-references", "--project", "p", web],
            ["--create-private", web], ["--create-private", "a/b", "--local"], ["--create-private"],
            ["--local", "--ssh-config", "x", web], ["--factory", "Bad_Name", web], ["--factory", "nope", web],
            ["--factory", "fab", "--ssh-config", str(self.template.parent / "p/operator/fab/loose.ssh"), web],
            ["--factory", "fab", "--ssh-config", "/nonexistent/ssh", web],
            ["--factory", "fab", "--workspace", str(self.template.parent / "p/repos"), web],
            ["--factory", "fab", web + "/sub"], ["--factory", "fab", "./nope"],
            ["--factory", "fab", web, "--branch", "bad..name"], ["--factory", "fab", web, "--branch", "x.lock"], ["--factory", "fab", web, "--branch", "x."],
            ["--factory", "fab", web, "--branch", "x/"],
            ["--factory", "fab", web, "--branch", "missing"], ["--factory", "fab", web, "--project=-x"],
            ["--factory", "fab", web, "Web=" + tools], ["--factory", "fab", "a b=" + web],
            ["--factory", "fab", web, "--preserve-assets", str(self.template.parent / "p/assets.json")],
            ["--factory", "fab", web, "--preserve-assets", str(self.template.parent / "p/dup.json")],
            ["--factory", "fab", web, "--preserve-assets", str(self.template.parent / "p/factory.json")],
            ["--factory", "fab", web, "--preserve-assets", str(self.template.parent / "p/none.json")],
            ["--factory", "fab", web, "--issue-ownership", "shared", "--approve", "0" * 64],
            ["--factory", "fab", web, "--policy", str(self.template.parent / "p/none.json")],
            ["--factory", "fab", web, "--policy", ""],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self.same(argv)

    def test_factory_registrations(self):
        base = dict(provider="ssh", host="fab", hostname="fab.example", home="/srv/h", prefix="/srv/p",
                    feed="/srv/f", trust="/srv/t.pem", slots=1, agents=[], projects=[], routes=[])
        aws = dict(provider="aws", account="123456789012", region="us-east-1", vpc="vpc-0123456789abcdef0",
                   subnet="subnet-0123456789abcdef0", az="us-east-1a", ami="ami-0123456789abcdef0",
                   bucket="acme-private-installers", profile="", instanceType="m7i.xlarge", storageGiB=200,
                   backupRecipient="", sshKey="", tailscaleParameter="", rex=False, slots=1, agents=[],
                   projects=[], routes=[])
        configs = [
            None, "[]", {}, dict(base, provider="gcp"), dict(base, extra=1), dict(base, slots=0),
            dict(base, slots=True), dict(base, agents=["claude", "claude"]), dict(base, agents=["gpt"]),
            dict(base, projects=["a.."]), dict(base, home="/srv//h"), dict(base, home="/srv/h/"),
            dict(base, trust="relative"), dict(base, host="-x"), dict(base, publicIpv4=True), base,
            aws, dict(aws, cpuCredits="unlimited"), dict(aws, cpuCredits="unlimited", instanceType="t3.large"),
            dict(aws, cpuCredits="fast"), dict(aws, publicIpv4=1), dict(aws, az="us-east-2a"),
            dict(aws, region="cn-north-1", az="cn-north-1a"), dict(aws, storageGiB=10), dict(aws, rex=True),
            dict(aws, backupRecipient="age1" + "q" * 58), dict(aws, vpc="vpc-123"), dict(aws, profile="a" * 101),
            dict(aws, tailscaleParameter="/a/b"), dict(aws, tailscaleParameter="a"),
            dict(aws, cpuCredits="unlimited", instanceType=5),
        ]
        self.build(factory=False)
        self.keep()
        folder = self.template / "operator/reg"
        folder.mkdir(mode=0o700)
        for config in configs:
            with self.subTest(config=config):
                for f in folder.iterdir():
                    f.unlink()
                if config is not None:
                    text = config if isinstance(config, str) else json.dumps(config)
                    (folder / "factory.json").write_text(text)
                    c = json.loads(text)
                    (folder / "deployment.json").write_text(json.dumps(dict(
                        config=sha(encode(c)) if isinstance(c, dict) else "", name="reg", controller="a" * 32)))
                self.same(["--factory", "reg", "repos/none"])

    def test_preview_check_and_apply_through_ssh(self):
        self.build()
        self.keep()
        web = self.template.parent / "p/repos/web"
        tools = self.template.parent / "p/repos/tools"
        preview = ["--factory", "fab", str(web), f"Tools={tools}", "--project", "shop"]
        results = self.same(
            preview, [*preview, "--check"],
            lambda out: [*preview, "--approve", digest(out[0])],
            lambda out: [*preview, "--approve", digest(out[0])],
            [*preview, "--check"], [*preview, "--approve", "f" * 64], [*preview, "--issue-ownership", "shared"])
        self.assertEqual(results[0]["result"]["observed"]["state"], "new", results[0])
        self.assertEqual(results[2]["result"]["state"], "enrolled", results[2])
        self.assertTrue(results[3]["result"]["replayed"])
        self.assertEqual(results[6]["reason"], "ownership_mismatch")

    def test_adding_a_repository_to_a_project(self):
        self.build()
        web = self.p / "repos/web"
        self.enroll_in_template("--factory", "fab", str(web), "--project", "shop")
        (self.p / "policy.json").write_text('{"static_only": true}')
        (self.p / "list.json").write_text("[1]")
        self.keep()
        p = self.template.parent / "p"
        add = ["--add", "--factory", "fab", "--project", "shop", f"Tools={p / 'repos/tools'}"]
        results = self.same(
            add, [*add, "--check"], [*add, "--approve", "f" * 64],
            lambda out: [*add, "--approve", digest(out[0])],
            lambda out: [*add, "--approve", digest(out[0])], [*add, "--check"])
        self.assertEqual(results[0]["result"]["observed"]["state"], "new", results[0])
        self.assertEqual(results[2]["reason"], "approval_mismatch")
        self.assertTrue(results[4]["result"]["replayed"], results[4])
        with_policy = [*add, "--policy", p / "policy.json"]
        self.same(with_policy, lambda out: [*with_policy, "--approve", digest(out[0])])
        for argv in ([*add, "--policy", p / "list.json"], [*add, "--policy", p / "none.json"],
                     ["--add", "--factory", "fab", f"Tools={p / 'repos/tools'}"],
                     ["--add", "--factory", "fab", "--project", "shop"],
                     [*add, f"Web={p / 'repos/web'}"], [*add, "--issue-ownership", "shared"],
                     [*add, "--workspace", p / "repos"], [*add, "--preserve-assets", p / "policy.json"],
                     ["--add", "--factory", "fab", "--project", "-x", f"Tools={p / 'repos/tools'}"],
                     ["--add", "--factory", "nope", "--project", "shop", f"Tools={p / 'repos/tools'}"]):
            with self.subTest(argv=argv):
                self.same(argv)

    def test_local_bootstrap_and_workspace(self):
        self.build(factory=False)
        self.keep()
        p = self.template.parent / "p"
        cases = [["--local", "--workspace", p / "repos"], ["--workspace", p / "repos", "--local", "--check"]]
        self.same(*cases, env=dict(MW_HOME=str(p / "home")))
        self.same(cases[0], lambda out: [*cases[0], "--approve", digest(out[0])],
                  lambda out: [*cases[0], "--approve", digest(out[0])],
                  env=dict(MW_HOME=str(p / "home")))
        # No registration and no local home: which one is not said.
        self.same([p / "repos/web"], env=dict(MW_HOME=str(p / "nohome")))


    def enroll_in_template(self, *argv):
        """Enroll with the script while building the template, so later cases see a neighbour."""
        env = self.env()
        preview = self.call("python", [*argv], env)
        digest = json.loads(preview.stdout)["result"]["plan_sha256"]
        done = self.call("python", [*argv, "--approve", digest], env)
        self.assertEqual(json.loads(done.stdout)["result"]["state"], "enrolled", done.stdout)
        for name in ("gh", "git", "ssh", "python3"):
            (self.p / f"{name}.log").unlink(missing_ok=True)

    def github(self):
        """A stand-in GitHub: Builder/Garden and Builder/Shed (private, in this factory's circle)
        and Other/Plot (another owner)."""
        p = self.p
        shed = self.source("shed-src", {"name": "shed"}, branch="trunk")
        plot = self.source("plot-src", {"name": "plot"}, branch="trunk")
        self.git_in(p / "github/Builder", "clone", "-q", "--bare", str(shed), "Shed.git")
        (p / "github/Other").mkdir()
        self.git_in(p / "github/Other", "clone", "-q", "--bare", str(plot), "Plot.git")
        people = lambda *ids: {"body": [dict(id=i, login=f"u{i}") for i in ids]}
        other = dict(login="Other", id=30, type="Organization")
        self.world.update({
            "repos/Builder/Garden": {"body": repository()},
            "repos/Builder/Shed": {"body": repository(name="Shed", rid=42)},
            "repos/Other/Plot": {"body": repository(owner="Other", name="Plot", rid=43, owner_id=30)},
            "repos/Builder/Garden/collaborators?affiliation=all&per_page=100": people(10, 11),
            "repos/Builder/Shed/collaborators?affiliation=all&per_page=100": people(10, 12),
        })
        self.world["repos/Other/Plot"]["body"]["owner"] = other
        (p / "world.json").write_text(json.dumps(self.world))

    def test_github_sources_and_placement(self):
        self.build()
        self.github()
        self.enroll_in_template("--factory", "fab", "Builder/Shed")
        self.keep()
        base = ["--factory", "fab"]
        for argv in (["Builder/Garden"], ["https://github.com/Builder/Garden.git"], ["github.com/Builder/Garden/"],
                     ["Builder/Garden", "--branch", "trunk"], ["Other/Plot"], ["Builder/Missing"],
                     ["Builder/Garden", f"web={self.p / 'repos/web'}"], ["Builder/Garden", "Builder/Garden"],
                     ["Builder/Shed"], ["Builder/Garden", "--project", "garden", "--check"]):
            with self.subTest(argv=argv):
                self.same([*base, *argv])
        garden = [*base, "Builder/Garden"]
        self.same(garden, lambda out: [*garden, "--approve", digest(out[0])])
        # A full first page of collaborators may not be all of them: the circle is unknown.
        world = json.loads((self.template / "world.json").read_text())
        for count in (99, 100):
            with self.subTest(collaborators=count):
                world["repos/Builder/Garden/collaborators?affiliation=all&per_page=100"] = {
                    "body": [dict(id=10 + i, login=f"u{i}") for i in range(count)]}
                (self.template / "world.json").write_text(json.dumps(world))
                self.same(garden)

    def test_github_replies_that_refuse(self):
        self.build(factory=False)
        self.github()
        self.keep()
        rows = {
            "archived": repository(archived=True), "public": repository(private="yes"),
            "renamed": repository(full_name="Builder/Other"), "no_id": repository(id=0),
            "bool_id": repository(id=True), "branch": repository(default_branch="a..b"),
            "owner": dict(repository(), owner="Builder"), "suspended": dict(repository(), owner=dict(
                login="Builder", id=10, suspended_at="2026-01-01")),
        }
        replies = [{"body": row} for row in rows.values()] + [
            {"status": 404, "body": {"message": "Not Found"}}, {"status": 403, "body": {}},
            {"status": 200, "body": [], "exit": 0}, {"status": 200, "body": {}, "exit": 1},
            {"raw": "garbage"}, {"raw": "HTTP/2.0 200 OK\r\nbroken header\r\n\r\n{}"},
            {"raw": "HTTP/2.0 2OO OK\r\n\r\n{}"}, {"raw": "HTTP/2.0 200 OK\r\n\r\n{\"a\": 1, \"a\": 2}"},
            {"headers": {"X-GitHub-SSO": "required"}, "body": repository()},
            {"raw": "HTTP/2.0 200 OK\x85X: y\r\n\r\n" + json.dumps(repository())},
            {"raw": "HTTP/2.0 200 OK\r\nA:\xa0b\xa0\r\n\r\n" + json.dumps(repository())},
        ]
        world = json.loads((self.template / "world.json").read_text())
        for reply in replies:
            with self.subTest(reply=reply):
                world["repos/Builder/Garden"] = reply
                (self.template / "world.json").write_text(json.dumps(world))
                self.same(["--local", "Builder/Garden"], env=dict(MW_HOME=str(self.p / "home")))

    def test_branch_rules(self):
        self.build(factory=False)
        self.github()
        base = "repos/Builder/Garden"
        page = "?per_page=100&page="
        branches = [dict(name="trunk", commit=dict(sha="b" * 40), protected=True, protection=dict(enabled=True)),
                    dict(name="release/one", commit=dict(sha="c" * 40), protected=False)]
        self.world.update({
            base + "/branches" + page + "1": {"body": branches},
            base + "/rules/branches/trunk" + page + "1": {"body": [
                dict(type="pull_request", parameters=dict(required_approving_review_count=1, ratio=0.5)),
                dict(type="deletion")]},
            base + "/branches/trunk/protection": {"body": dict(url="https://example.test", enforce_admins=True)},
            base + "/rules/branches/release%2Fone" + page + "1": {"body": []},
        })
        self.keep()
        world = json.loads((self.template / "world.json").read_text())

        def case(fallback=None, **changes):
            (self.template / "world.json").write_text(json.dumps(dict(world, **changes)))
            return self.same(["--branch-rules", "src=Builder/Garden"], fallback=fallback)

        result = case()[0]
        self.assertEqual(result["result"]["rules"]["src"]["default"], "trunk", result)
        more = {"body": branches, "headers": {"Link": '<x>; rel="next"', "X-Oauth-Scopes": "repo"}}
        for changes in (
            {base + "/branches" + page + "1": more, base + "/branches" + page + "2": {"body": []}},
            {base + "/branches" + page + "1": more, base + "/branches" + page + "2": more},
            {base + "/branches" + page + "1": {"body": [dict(branches[0], protected=1)]}},
            {base + "/branches" + page + "1": {"body": [dict(branches[0], name="a//b")]}},
            {base + "/branches" + page + "1": {"body": [branches[0], branches[0]]}},
            {base + "/branches" + page + "1": {"body": [dict(branches[0], commit=dict(sha="x"))]}},
            {base + "/branches/trunk/protection": {"status": 404, "body": {"message": "Not Found"}}},
            {base + "/branches/trunk/protection": {"body": {"url": "u"}}},
            {base + "/rules/branches/trunk" + page + "1": {"body": [dict(type="Bad")]}},
            {base + "/branches" + page + "1": [{"body": branches}, {"body": branches[:1]}]},
            {base: [{"body": repository()}, {"body": repository(id=99)}]},
            {base: {"body": repository(default_branch="main")}},
        ):
            with self.subTest(changes=list(changes)):
                case(**changes)
        # A rule GitHub might send that serde cannot hold exactly: the script reads it.
        big = {base + "/rules/branches/trunk" + page + "1": {"text": '[{"type": "x", "n": %d}]' % 2**70}}
        self.assertEqual(case(fallback="github_json_inexact", **big)[0]["ok"], True)

    def test_private_repository_creation(self):
        self.build(factory=False)
        self.github()
        user = {"body": dict(login="Builder", id=10, type="User"), "headers": {"X-Oauth-Scopes": "repo, read:org"}}
        new = repository(name="New", rid=77)
        self.world.update({
            "user": user,
            "repos/Builder/New": [{"status": 404, "body": {"message": "Not Found"}}] * 2 + [{"body": new}],
            "POST user/repos": {"status": 201, "body": new},
            "user/memberships/orgs/Forge": {"body": dict(organization=dict(login="Forge", id=21),
                                                         role="admin", state="active")},
            "orgs/Forge": {"body": dict(login="Forge", id=21, owned_private_repos=3)},
            "repos/Forge/Plot": [{"status": 404, "body": {"message": "Not Found"}}] * 2 + [
                {"body": repository(owner="Forge", name="Plot", rid=78, owner_id=21)}],
            "POST orgs/Forge/repos": {"status": 201, "body": repository(owner="Forge", name="Plot", rid=78,
                                                                        owner_id=21)},
        })
        self.world["repos/Forge/Plot"][2]["body"]["owner"]["login"] = "Forge"
        self.world["POST orgs/Forge/repos"]["body"]["owner"]["login"] = "Forge"
        self.keep()
        world = json.loads((self.template / "world.json").read_text())

        def approve(repo):
            return lambda out: ["--create-private", repo, "--approve-create", digest(out[0])]

        for repo in ("Builder/New", "Forge/Plot", "builder/new"):
            with self.subTest(repo=repo):
                self.same(["--create-private", repo], approve(repo), approve(repo),
                          ["--create-private", repo], ["--create-private", repo, "--approve-create", "0" * 64])
        for changes in ({"POST user/repos": {"status": 500, "body": {"message": "x"}}},
                        {"POST user/repos": {"status": 201, "body": repository(name="New", rid=77, private=False)}},
                        {"user": dict(user, headers={"X-Oauth-Scopes": "read:org"})},
                        {"user": [user, user, {"body": dict(login="Someone", id=11, type="User")}]},
                        {"repos/Builder/New": {"body": new}}):
            with self.subTest(changes=list(changes)):
                (self.template / "world.json").write_text(json.dumps(dict(world, **changes)))
                self.same(["--create-private", "Builder/New"], approve("Builder/New"), approve("Builder/New"))
        (self.template / "world.json").write_text(json.dumps(world))
        self.same(["--create-private", "Forge/Plot"], env=dict(GH_TOKEN="x"))

    def test_preserved_assets_and_issue_ownership(self):
        self.build()
        web = self.p / "repos/web"
        (web / "data.jsonl").write_text('{"a": 1}\n')
        self.git_in(web, "add", "data.jsonl")
        self.git_in(web, "commit", "-qm", "data")
        oid = self.git_in(web, "rev-parse", "HEAD:data.jsonl")
        (self.p / "assets.json").write_text(json.dumps({"web": {"data.jsonl": oid}}))
        self.keep()
        preview = ["--factory", "fab", str(web), "--preserve-assets", str(self.p / "assets.json"),
                   "--issue-ownership", "shared"]
        results = self.same(preview, lambda out: [*preview, "--approve", digest(out[0])], [*preview[:-2], "--check"],
                            ["--factory", "fab", str(web), "--check"], [*preview[:-2], "--issue-ownership", "factory"])
        self.assertEqual(results[1]["result"]["issue_ownership"], "shared", results[1])

    def test_reference_recovery_and_the_host_refusing(self):
        self.build()
        self.keep()
        self.same(["--recover-references", "--project", "shop", "--factory", "fab"],
                  ["--recover-references", "--project", "shop", "--factory", "fab", "--check"],
                  ["--recover-references", "--project", "shop", "--factory", "fab", "--approve", "a" * 64])

    def test_values_rust_cannot_hold_go_to_the_script(self):
        self.build(factory=False)
        folder = self.p / "operator/reg"
        folder.mkdir(mode=0o700)
        (folder / "factory.json").write_text('{"provider": "ssh", "slots": %d}' % 2**70)
        (folder / "deployment.json").write_text("{}")
        (self.p / "bad.json").write_text('{"web": {"a.jsonl": 1}, "x": [1,')
        self.keep()
        self.same(["--factory", "reg", "repos/none"], fallback="inexact_json")
        self.same(["--local", str(self.p / "repos/web"), "--preserve-assets", str(self.p / "bad.json")],
                  env=dict(MW_HOME=str(self.p / "mwhome")), fallback="unreadable_json")

    def test_a_creation_reply_rust_cannot_hold_is_refused(self):
        """After the POST nothing can go to the script: the documented difference (Python keeps
        the repository; Rust leaves the receipt pending, so the next approval checks GitHub)."""
        self.build(factory=False)
        self.github()
        user = {"body": dict(login="Builder", id=10, type="User")}
        huge = json.dumps(repository(name="New", rid=77)).replace('"id": 77', '"id": %d' % 2**70)
        self.world.update({"user": user,
                           "repos/Builder/New": [{"status": 404, "body": {"message": "Not Found"}}] * 2 + [
                               {"status": 200, "text": huge}],
                           "POST user/repos": {"status": 201, "text": huge}})
        self.keep()
        steps = [["--create-private", "Builder/New"],
                 lambda out: ["--create-private", "Builder/New", "--approve-create", digest(out[0])]]
        py = self.scenario("python", steps, {})
        rs = self.scenario("rust", steps, {})
        self.assertEqual(json.loads(py[0][1].stdout)["result"]["id"], 2**70)
        self.assertEqual(json.loads(rs[0][1].stdout), dict(schema=1, ok=False, reason="github_creation_unknown_check_github"))
        receipt = [json.loads(body) for name, _, body in rs[2] if name.startswith(".github-enroll/") and body]
        self.assertTrue(receipt[0]["pending"], receipt)
        # The same calls up to the POST; the script then reads the repository back.
        self.assertEqual(py[1]["gh"].splitlines()[:-1], rs[1]["gh"].splitlines())

    def test_the_issue_ownership_question(self):
        """On a terminal the preview asks who owns issue triage; the answer picks the plan."""
        import pty
        self.build()
        self.keep()
        web = str(self.p / "repos/web")
        for answer in (b"\n", b"n\n", b"No\r\n", b" y \n", b"maybe\n", b""):
            with self.subTest(answer=answer):
                seen = []
                for engine in ("python", "rust"):
                    if self.p.exists():
                        shutil.rmtree(self.p)
                    shutil.copytree(self.template, self.p, symlinks=True)
                    main, side = pty.openpty()
                    cmd = ([self.python, "-I", "-B", str(SCRIPT)] if engine == "python" else [BIN, "enroll"])
                    proc = subprocess.Popen([*cmd, "--factory", "fab", web], stdin=side, stderr=side,
                                            stdout=subprocess.PIPE, env=self.env())
                    os.close(side)
                    os.write(main, answer or b"\x04")
                    out = proc.stdout.read()
                    proc.wait(timeout=300)
                    prompt = b""
                    while True:
                        try:
                            chunk = os.read(main, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        prompt += chunk
                    os.close(main)
                    seen.append((proc.returncode, normalize(out), prompt.replace(answer.replace(b"\n", b"\r\n"), b"")))
                self.assertEqual(seen[1], seen[0])

def digest(result):
    """The plan digest a preview printed, or one that approves nothing."""
    data = json.loads(result.stdout) if result.stdout.startswith(b"{") else {}
    return data.get("result", {}).get("plan_sha256", "0" * 64)


def normalize(out):
    """What may differ between two runs of the same steps: the controller a bootstrap creates (a
    random UUID, named here in order of appearance), its intelligence commit, and the name of the
    temporary folders the packet is built and read in, and where a repository is staged."""
    text = out.decode() if isinstance(out, bytes) else out
    for key in VOLATILE:
        text = re.sub(rf'"{key}": "[0-9a-f]+"', f'"{key}": "*"', text)
    text = re.sub(r"/tmp[a-z0-9_]{8}(?![a-z0-9_])", "/tmp*", text)
    # The controller stages a repository it adds to a project in one as well.
    text = re.sub(r"/\.join-[a-z0-9_]{8}(?![a-z0-9_])", "/.join-*", text)
    names = {}
    text = re.sub(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", lambda m: names.setdefault(m[0], f"uuid{len(names)}"), text)
    return text.encode() if isinstance(out, bytes) else text


FALLBACKS = ".engine-fallbacks.jsonl"


if __name__ == "__main__":
    unittest.main()
