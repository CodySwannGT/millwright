"""`millwright session` in Rust against scripts/session.py, the script it ports (#234).

Both sides start from copies of the same factory home with one ticket, and take the same steps:
a measured session from start through watch, pause, two resumes and seal, and the ways a step
fails. Each step must print the same output, exit the same way and send the same requests: the
controller keeps each `effort.*` request's ID and fingerprint, and those must be identical, as
must the effort records. Only times the controller writes, which read the clock, may differ.
A watch lasts 3 seconds, so that on a busy machine both sides still read the record again before
they stop (which one they print depends on that).
After each step every record must be the same but for those times, and the Rust side then goes on
from a copy of Python's home: a digest of records, such as the handoff packet a resume names, holds
the times, so a second that passed between the two sides would change it.
Command lines the port leaves to the script must be left to it, with a line in the private
fallback record and nothing else.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from helper import BIN, Factory

SECRET = "secret-message"


def clocked(v, now):
    """Replace times near now, which each side writes when it runs."""
    if isinstance(v, dict):
        return {k: clocked(x, now) for k, x in v.items()}
    if isinstance(v, list):
        return [clocked(x, now) for x in v]
    if type(v) in (int, float) and abs(v - now) < 10**6:
        return "T"
    return v


class SessionEngines(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        base = self.root / "base"
        base.mkdir(mode=0o700)
        f = Factory(home=base / "home")
        f("project.create", id="garden", missions=[dict(id="learn", title="Learn", needs=[dict(kind="factory")])])
        self.ticket = f("ticket.submit", project="garden", title="Improve handoff")["id"]
        self.sides, self.packets = {}, {}
        for engine in ("python", "rust"):
            side = self.root / engine
            shutil.copytree(base, side, symlinks=True)
            side.chmod(0o700)
            self.sides[engine] = side

    def log(self, side, name, n, model="small", **usage):
        path = side / (name + ".jsonl")
        with path.open("a") as sink:
            def append(kind, **data):
                print(json.dumps(dict(type=kind, payload=data)), file=sink)
            if not path.stat().st_size:
                append("session_meta", id=name)
                append("turn_context", model=model)
                append("message", text=SECRET)
            counts = dict(input_tokens=n, cached_input_tokens=n // 2, output_tokens=n, total_tokens=2 * n)
            counts.update(usage)
            append("event_msg", type="token_count", info=dict(total_token_usage=counts))
        return path

    def both(self, write):
        for side in self.sides.values():
            write(side)

    def run_side(self, engine, argv):
        side = self.sides[engine]
        env = dict(os.environ, MW_HOME=str(side / "home"))
        env.pop("MW_ENGINE", None)
        if engine == "python":
            env["MW_ENGINE"] = "python"
        args = [a.replace("SIDE/", f"{side}/").replace("PACKET", self.packets.get(engine, "")) for a in argv]
        p = subprocess.run([BIN, "session", *args], capture_output=True, env=env, timeout=120)
        self.assertNotIn(SECRET.encode(), p.stdout + p.stderr)
        return p

    def state(self, engine):
        db = sqlite3.connect(self.sides[engine] / "home" / "state.db")
        try:
            requests = sorted(db.execute("select id, fingerprint from requests"))
            efforts = [json.loads(d) for (d,) in db.execute("select data from records where kind='effort' order by id")]
        finally:
            db.close()
        return requests, efforts

    def records(self, engine):
        db = sqlite3.connect(self.sides[engine] / "home" / "state.db")
        try:
            return [[k, i, json.loads(d)] for k, i, d in db.execute("select kind, id, data from records order by kind, id")]
        finally:
            db.close()

    def same_home(self):
        """The Rust side goes on from Python's home, so both read the same times."""
        home = self.sides["rust"] / "home"
        shutil.rmtree(home)
        shutil.copytree(self.sides["python"] / "home", home, symlinks=True)

    def fallbacks(self, engine):
        path = self.sides[engine] / "home.engine-fallbacks.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def step(self, *argv, fails=False, declined=False):
        now = time.time()
        before, py_before = len(self.fallbacks("rust")), len(self.fallbacks("python"))
        py, rs = self.run_side("python", argv), self.run_side("rust", argv)
        self.assertEqual(rs.returncode, py.returncode, (argv, py.stderr, rs.stderr))
        self.assertEqual(bool(py.returncode), fails, (argv, py.stderr))
        self.assertEqual(rs.stderr, py.stderr, argv)
        if py.stdout.strip().startswith(b"{"):
            self.assertEqual(clocked(json.loads(rs.stdout), now), clocked(json.loads(py.stdout), now), argv)
        else:
            self.assertEqual(rs.stdout, py.stdout, argv)
        (py_requests, py_efforts), (rs_requests, rs_efforts) = self.state("python"), self.state("rust")
        self.assertEqual(rs_requests, py_requests, argv)
        self.assertEqual(clocked(rs_efforts, now), clocked(py_efforts, now), argv)
        self.assertEqual(clocked(self.records("rust"), now), clocked(self.records("python"), now), argv)
        self.same_home()
        added = self.fallbacks("rust")[before:]
        self.assertEqual([r["op"] for r in added], ["session"] if declined else [], (argv, added))
        self.assertEqual(self.fallbacks("python")[py_before:], [])
        self.steps += 1
        return json.loads(py.stdout) if py.stdout.strip().startswith(b"{") else py.stderr.decode()

    def test_sessions(self):
        self.steps = 0
        t = ["--ticket", self.ticket]
        start = ["--revision", "1", "--group", "docs", "--probability", "0.8",
                 "--input", "8", "--read", "4", "--output", "9"]
        # Usage the port leaves to the script: help, an abbreviation, a missing option, a bad value.
        self.step("-h", declined=True)
        self.step("start", "-h", declined=True)
        self.step("watch", *t, "--fil", "SIDE/one.jsonl", fails=True, declined=True)
        self.step("start", *t, "--file", "SIDE/one.jsonl", fails=True, declined=True)
        self.step("watch", *t, "--file", "SIDE/one.jsonl", "--seconds", "0", fails=True, declined=True)
        self.step("start", *t, "--file", "SIDE/one.jsonl", *start[:5], "inf", *start[6:], fails=True, declined=True)
        self.step("resume", *t, "--file", "SIDE/one.jsonl", "--kind", "review", fails=True, declined=True)
        self.step("start", *t, "--file", "SIDE/one.jsonl", *start, "--input", "-1", fails=True, declined=True)
        # Nothing measured yet, and files the script cannot read.
        self.assertEqual(self.step("checkpoint", *t, "--file", "SIDE/one.jsonl", fails=True), "missing\n")
        self.step("start", *t, "--file", "SIDE/missing.jsonl", *start, fails=True)
        self.step("start", *t, "--file=", *start, fails=True)
        self.both(lambda s: (s / "cut.jsonl").write_bytes(b'{"type": "session_meta", "payload": {"id": "x"}}'))
        self.step("start", *t, "--file", "SIDE/cut.jsonl", *start, fails=True)
        self.both(lambda s: self.log(s, "cached", 4, cache_write_input_tokens=1))
        self.step("start", *t, "--file", "SIDE/cached.jsonl", *start, fails=True)
        self.both(lambda s: self.log(s, "bool", 2, total_tokens=4.0, output_tokens=True))
        self.step("start", *t, "--file", "SIDE/bool.jsonl", *start, fails=True)
        self.both(lambda s: (s / "nan.jsonl").write_bytes(b'{"type": "x", "v": NaN}\n' + (s / "cached.jsonl").read_bytes()))
        self.step("start", *t, "--file", "SIDE/nan.jsonl", *start, fails=True, declined=True)
        # A measured session from start to seal. A float total equals the ints, as in Python.
        self.both(lambda s: self.log(s, "one", 2, total_tokens=4.0))
        self.step("start", f"--ticket={self.ticket}", "--file", "SIDE/./one.jsonl", *start)
        self.both(lambda s: self.log(s, "one", 4))
        self.assertEqual(self.step("watch", *t, "--file", "SIDE/one.jsonl", "--seconds", "3")["receipts"], 1)
        self.step("watch", *t, "--file", "SIDE/one.jsonl", "--seconds", "3")
        self.step("checkpoint", *t, "--file", "SIDE/one.jsonl")
        self.both(lambda s: self.log(s, "one", 6))
        paused = self.step("pause", *t, "--file", "SIDE/one.jsonl", "--summary", "Überprüfe den Leitfaden ✓",
                           "--evidence", "guide", "--evidence=second")
        for engine, side in self.sides.items():
            p = subprocess.run([BIN, "rpc"], input=json.dumps(dict(schema=1, op="handoff.packet", args=dict(ticket=self.ticket), request="packet-1")),
                               capture_output=True, text=True, env=dict(os.environ, MW_HOME=str(side / "home")), timeout=60)
            self.packets[engine] = json.loads(p.stdout)["result"]["digest"]
        review = ["--expected", str(paused["rev"]), "--probability", "2.5e-1", "--packet", "PACKET",
                  "--kind", "correction", "--summary", "The guide needs its own check", "--evidence", "receipt"]
        self.step("resume", *t, "--file", "SIDE/one.jsonl", *review, fails=True)
        self.both(lambda s: self.log(s, "two", 1))
        bad = list(review)
        bad[5] = "0" * 64
        self.step("resume", *t, "--file", "SIDE/two.jsonl", *bad, fails=True)
        self.step("resume", *t, "--file", "SIDE/two.jsonl", *review)
        self.both(lambda s: self.log(s, "two", 8))
        self.step("seal", *t, "--file", "SIDE/two.jsonl", "--tree", "5" * 40, "--build", "SELF-" + "5" * 12)
        self.assertEqual(self.step("checkpoint", *t, "--file", "SIDE/two.jsonl", fails=True), "inactive_meter\n")
        self.step("watch", *t, "--file", "SIDE/two.jsonl", "--seconds", "3")
        self.assertEqual(len(self.state("rust")[0]), len(self.state("python")[0]))
        self.assertGreaterEqual(len(self.state("python")[0]), 5)


if __name__ == "__main__":
    unittest.main()
