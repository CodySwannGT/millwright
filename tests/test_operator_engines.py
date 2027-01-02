"""`millwright factory agent` and `factory mcp` in Rust against scripts/operator_agent.py (#234).

Each case builds the same state at the same path, runs the script (`MW_ENGINE=python`), rebuilds
it, and runs Rust. Output, exit status and the files left behind must be identical. Command lines
the port leaves to the script must be left to it, with a line in the private fallback record.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from helper import BIN, reproduced_python


def tree(base):
    """Every path under base with its kind, permission bits, link count and content."""
    out = {}
    if not os.path.lexists(base):
        return out
    for dirpath, dirs, files in os.walk(base):
        for name in sorted(dirs + files):
            p = Path(dirpath, name)
            st = p.lstat()
            kind = "link" if p.is_symlink() else "dir" if p.is_dir() else "fifo" if p.is_fifo() else "file"
            body = os.readlink(p) if kind == "link" else p.read_bytes() if kind == "file" else None
            out[str(p.relative_to(base))] = (kind, st.st_mode & 0o7777, st.st_nlink if kind == "file" else 0, body)
    return out


PLAN = dict(provider="ssh", name="forge", slots=2, agents=["sensitive"], rex=False, tailscale=True,
            resources=["a", "b"], permissions=[], plan_sha256="2" * 64,
            estimate=dict(scope="sensitive", monthly_usd=None), key="sensitive")
STATUS = dict(provider="ssh", name="forge", state="partial", autonomous=False, observed=1700000000,
              checks=[dict(id="worker", state="blocked", owner="human", reason="sensitive"),
                      dict(id="sensitive", state="unknown", owner="agent"),
                      dict(id="other", state="partial", owner="none"),
                      dict(id="rex", state="ready", owner="agent"),
                      dict(id="\u00e9", state="off", owner="none"),
                      dict(id="updates", state="restricted", owner="human"),
                      dict(id="health", state="partial", owner="agent")])


class OperatorEngines(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.mw = self.root / "mw"
        self.mw.mkdir(mode=0o700)
        python = reproduced_python()
        if python is None:
            self.fail("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        self.path = f"{python}:{os.environ['PATH']}"
        self.home = self.root / "case"

    def fallbacks(self):
        path = self.root / "mw.engine-fallbacks.jsonl"
        return [json.loads(line)["op"] for line in path.read_text().splitlines()] if path.exists() else []

    def run_side(self, engine, argv, build, env, stdin):
        if os.path.lexists(self.home):
            for dirpath, dirs, _ in os.walk(self.home):
                for d in dirs:
                    os.chmod(Path(dirpath, d), 0o700, follow_symlinks=False) if not Path(dirpath, d).is_symlink() else None
            shutil.rmtree(self.home)
        self.home.mkdir(mode=0o700)
        extra = build(self.home) or {}
        e = dict(PATH=self.path, MW_HOME=str(self.mw), HOME=str(self.home))
        e.update(extra)
        e.update(env)
        e = {k: v for k, v in e.items() if v is not None}
        if engine == "python":
            e["MW_ENGINE"] = "python"
        p = subprocess.run([BIN, "factory", *argv], input=stdin, capture_output=True, env=e, cwd=self.root,
                           timeout=120)
        os.chmod(self.home, 0o700)
        return p, tree(self.home)

    def case(self, *argv, build=lambda home: None, env=None, stdin=b"", declined=False):
        before = len(self.fallbacks())
        (py, py_tree), (rs, rs_tree) = (self.run_side(e, argv, build, env or {}, stdin) for e in ("python", "rust"))
        self.assertEqual((rs.returncode, rs.stdout.decode()), (py.returncode, py.stdout.decode()),
                         (argv, py.stderr[-2000:], rs.stderr[-2000:]))
        if not declined:
            self.assertEqual(rs.stderr, py.stderr, argv)
        self.assertEqual(rs_tree, py_tree, argv)
        self.assertEqual(self.fallbacks()[before:], ["operator_agent"] if declined else [], argv)
        return py.stdout.decode()

    def test_agent(self):
        skill = lambda home, base: home / base / "skills" / "millwright-operator" / "SKILL.md"
        real = (Path(__file__).resolve().parents[1] / "skills/millwright-operator/SKILL.md").read_bytes()

        def installed(base, body=None, mode=0o600):
            def build(home):
                p = skill(home, base)
                p.parent.mkdir(parents=True, mode=0o700)
                p.write_bytes(real if body is None else body)
                p.chmod(mode)
            return build

        out = self.case("agent")
        self.assertIn('"state": "create"', out)
        self.case("agent", "--name", "forge", "--remote")
        self.case("agent", "--name=forge", "--client", "claude")
        for client in ("codex", "claude"):
            out = self.case("agent", "--install", "--client", client, "--name", "forge")
            self.assertIn('"installed"', out)
        self.assertIn('"current"', self.case("agent", "--install", "--client", "codex", build=installed(".agents")))
        self.case("agent", build=installed(".agents"))
        for body in (b"Private edits", real + b"x", real[:-1] + b"X", b""):
            self.case("agent", "--install", "--client", "codex", build=installed(".agents", body))
        self.case("agent", "--install", "--client", "codex", build=installed(".agents", mode=0o620))

        def linked(home):
            (home / "away").mkdir()
            (home / ".agents").symlink_to(home / "away")
        self.case("agent", "--install", "--client", "codex", build=linked)

        def file_link(home):
            installed(".claude")(home)
            p = skill(home, ".claude")
            os.link(p, home / "second")
        self.case("agent", "--install", "--client", "claude", build=file_link)

        def sym_file(home):
            p = skill(home, ".claude")
            p.parent.mkdir(parents=True)
            (home / "target").write_bytes(real)
            p.symlink_to(home / "target")
        self.case("agent", "--install", "--client", "claude", build=sym_file)

        def as_dir(home):
            skill(home, ".claude").mkdir(parents=True)
        self.case("agent", "--install", "--client", "claude", build=as_dir)

        def fifo(home):
            p = skill(home, ".claude")
            p.parent.mkdir(parents=True)
            os.mkfifo(p)
        self.case("agent", "--install", "--client", "claude", build=fifo)

        def loose(home):
            (home / ".agents").mkdir(mode=0o700)
            os.chmod(home / ".agents", 0o770)
        self.case("agent", "--install", "--client", "codex", build=loose)

        def shut(home):
            (home / ".claude").mkdir(mode=0o700)
            os.chmod(home / ".claude", 0o500)
        self.case("agent", "--install", "--client", "claude", build=shut)
        self.case("agent", build=shut)

        def blocker(home):
            (home / ".agents").write_text("not a folder")
        self.case("agent", "--install", "--client", "codex", build=blocker)
        for home in ("", "relative/dir", "/", None):
            self.case("agent", env=dict(HOME=home))
        self.case("agent", "--install", "--client", "codex", env=dict(HOME=str(self.home) + "//./"))
        # Left to the script before any effect.
        for argv in (["agent", "--install"], ["agent", "--client", "other"], ["agent", "--name", "Forge"],
                     ["agent", "-h"], ["agent", "--inst"], ["agent", "--remote=yes"], ["agent", "x"],
                     ["agent", "--name", "-x"], ["agent", "--name"]):
            self.case(*argv, declined=True)

    def operator(self, plan=PLAN, status=STATUS, raw=None, config=True, mode=0o700):
        """A build for an operator home with one factory and its cached plan and status."""
        base = self.root / "example.json"
        if not base.exists():
            p = subprocess.run([BIN, "factory", "example", "ssh"], capture_output=True,
                               env=dict(PATH=self.path, HOME=str(self.root)), timeout=60, check=True)
            base.write_text(json.dumps(json.loads(p.stdout)["result"]))
            base.chmod(0o600)

        def build(home):
            state = home / "operator"
            env = dict(MW_OPERATOR_HOME=str(state))
            if config:
                subprocess.run([BIN, "factory", "init", "forge", "--config", str(base)], capture_output=True,
                               env=dict(PATH=self.path, HOME=str(home), **env), timeout=60, check=True)
            else:
                (state / "forge").mkdir(parents=True, mode=0o700)
            folder = state / "forge"
            for name, data in (("plan", plan), ("status", status)):
                if data is None:
                    continue
                path = folder / (name + ".json")
                path.write_bytes(raw[name] if raw and name in raw else json.dumps(data).encode())
                path.chmod(0o600)
            os.chmod(state, mode)
            return env
        return build

    def session(self, *tools, args=None):
        events = [dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18", capabilities={},
                                                              clientInfo=dict(name="test", version="1"))),
                  dict(method="notifications/initialized"), dict(id=2, method="tools/list")]
        for i, tool in enumerate(tools, 3):
            events.append(dict(id=i, method="tools/call", params=dict(name=tool, arguments=args or {})))
        return "".join(json.dumps(dict(jsonrpc="2.0", **e)) + "\n" for e in events).encode()

    def views(self, build):
        out = self.case("mcp", "--name", "forge", build=build, stdin=self.session("factory_plan", "factory_needs"))
        return [json.loads(line) for line in out.splitlines()][2:]

    def test_mcp(self):
        a, b = self.views(self.operator())
        self.assertFalse(a["result"]["isError"] or b["result"]["isError"], (a, b))
        self.assertIn("next", json.dumps(b))
        plans = [dict(PLAN, name="other"), dict(PLAN, provider="gcp"), dict(PLAN, provider="aws"), [PLAN], "x",
                 dict(PLAN, plan_sha256="A" * 64), dict(PLAN, plan_sha256=5), dict(PLAN, plan_sha256="2" * 63),
                 {k: v for k, v in PLAN.items() if k != "plan_sha256"}, {k: v for k, v in PLAN.items() if k != "name"}]
        for slots in (0, 1, 128, 129, True, 2.0, 10 ** 30, -1, "2", None):
            plans.append(dict(PLAN, slots=slots))
        plans += [dict(PLAN, rex="x"), {k: v for k, v in dict(PLAN, rex="x").items() if k != "tailscale"},
                  {k: v for k, v in PLAN.items() if k != "tailscale"}, dict(PLAN, tailscale=1)]
        for price in (0, -1, 12.5, -0.0, 1e-300, 10 ** 30, "5", True, [], 1e308):
            plans.append(dict(PLAN, estimate=dict(monthly_usd=price)))
        plans += [dict(PLAN, estimate=[1]), dict(PLAN, estimate="x"), dict(PLAN, estimate={}),
                  {k: v for k, v in PLAN.items() if k != "estimate"}, dict(PLAN, agents={}),
                  dict(PLAN, resources="x"), {k: v for k, v in PLAN.items() if k != "permissions"},
                  dict(PLAN, agents=list(range(300)))]
        for plan in plans:
            self.views(self.operator(plan=plan))
        for raw in (b'{"provider":"ssh","name":"forge","estimate":{"monthly_usd":NaN}}',
                    json.dumps(PLAN).replace('null', 'Infinity').encode(),
                    json.dumps(PLAN).replace('null', '1e400').encode(),
                    json.dumps(PLAN).replace('"slots": 2', '"slots": 2, "slots": 3').encode(),
                    b"not json", b""):
            self.views(self.operator(raw=dict(plan=raw)))
        statuses = [dict(STATUS, state="sensitive"), dict(STATUS, autonomous=1), dict(STATUS, state=[]),
                    {k: v for k, v in dict(STATUS, state="x").items() if k != "autonomous"},
                    dict(STATUS, provider="aws")]
        for observed in (0, -5, True, 1.5, 10 ** 30, None):
            statuses.append(dict(STATUS, observed=observed))
        statuses += [dict(STATUS, checks={}), dict(STATUS, checks=[]),
                     dict(STATUS, checks=[dict(id="x", state="ready", owner="none")] * 256),
                     dict(STATUS, checks=[dict(id="x", state="ready", owner="none")] * 257)]
        for item in ([1], "x", 5, None, dict(state="bad"), dict(state="ready"), dict(state="ready", owner="bot"),
                     dict(state="ready", owner="none"), dict(state="ready", owner="none", id=5),
                     dict(state="blocked", owner="human", id="\ud800"), dict(state=1, owner="none", id="x")):
            statuses.append(dict(STATUS, checks=[STATUS["checks"][0], item]))
        for status in statuses:
            self.views(self.operator(status=status))
        # The operator home and factory folder.
        self.views(self.operator(plan=None, status=None))
        self.views(self.operator(config=False))
        self.views(self.operator(mode=0o750))

        def linked(home):
            env = self.operator()(home)
            config = home / "operator/forge/factory.json"
            config.rename(home / "moved.json")
            config.symlink_to(home / "moved.json")
            return env
        self.views(linked)
        for operator_home in ("", "relative", None):
            def build(home, operator_home=operator_home):
                self.operator()(home)
                return dict(MW_OPERATOR_HOME=operator_home)
            self.views(build)

        def home_default(home):
            self.operator()(home)
            (home / "operator").rename(home / ".millwright-operator")
            return dict(MW_OPERATOR_HOME=None, HOME=str(home) + "/")
        self.views(home_default)
        # Scope.
        stdin = self.session("factory_plan", args=dict(path="sensitive")) + self.session("deploy")
        self.case("mcp", "--name", "forge", build=self.operator(), stdin=stdin)
        self.case("mcp", "--name", "forge", "--remote", build=self.operator(config=False, plan=None, status=None),
                  stdin=self.session("factory_status", "factory_plan"))
        for argv in (["mcp"], ["mcp", "--name", "forge", "--update-holds", "--remote"],
                     ["mcp", "--name", "forge", "--remote", "--approve-hold", "a" * 64], ["mcp", "--name", "x"],
                     ["mcp", "--name", "forge", "--client", "codex"], ["mcp", "-h"]):
            self.case(*argv, build=self.operator(), stdin=self.session("factory_plan"), declined=True)


if __name__ == "__main__":
    unittest.main()
