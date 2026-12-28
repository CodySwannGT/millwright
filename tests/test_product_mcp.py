"""Public MCP/API parity in fresh disposable copies, before and after the waitlist ticket."""

import contextlib
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class OrchardService(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.product = self.root / "service"
        shutil.copytree(ROOT / "examples/product", self.product, ignore=shutil.ignore_patterns("__pycache__"))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.db = self.root / "sandbox.sqlite"
        self.sequence = 0

    def start(self, waitlist=False):
        if waitlist:
            subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "apply", ROOT / "examples/edits/waitlist.patch"],
                cwd=self.product,
                env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
                check=True,
            )
        app = subprocess.Popen(
            [sys.executable, "-B", "server.py"],
            cwd=self.product,
            env={"PORT": str(self.port), "DB": str(self.db)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self.stop, app)
        for _ in range(100):
            try:
                if self.api("/health")[0] == 200:
                    return app
            except OSError:
                time.sleep(0.025)
        self.fail("Product unavailable")

    def stop(self, proc):
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)

    def api(self, path, **payload):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)) as connection:
            connection.request(
                "POST" if payload else "GET",
                path,
                json.dumps(payload) if payload else None,
                {"Content-Type": "application/json"},
            )
            r = connection.getresponse()
            return r.status, json.loads(r.read())


class OrchardMCP(OrchardService):
    def connect(self, *args):
        proc = subprocess.Popen(
            [sys.executable, "-IB", self.product / "orchard_mcp.py", "--port", str(self.port), *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=self.root,
            env={"DECOY": "sensitive-customer-payload"},
        )
        self.addCleanup(self.close, proc)
        self.client = proc
        self.assertEqual(self.rpc("tools/list")["error"]["code"], -32002)
        handshake = self.rpc(
            "initialize",
            protocolVersion="2025-11-25",
            capabilities={},
            clientInfo={"name": "tester", "version": "1"},
        )
        self.assertEqual(handshake["result"]["protocolVersion"], "2025-11-25")
        proc.stdin.write(json.dumps(dict(jsonrpc="2.0", method="notifications/initialized")) + "\n")
        return {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}

    def close(self, proc):
        if not proc.stdin.closed:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()
            stderr = proc.stderr.read()
            proc.stderr.close()
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertNotIn("sensitive-customer-payload", stderr)

    def rpc(self, method, **params):
        self.sequence += 1
        self.client.stdin.write(
            json.dumps(dict(jsonrpc="2.0", method=method, id=self.sequence, params=params)) + "\n"
        )
        self.client.stdin.flush()
        line = self.client.stdout.readline()
        self.assertNotIn("sensitive-customer-payload", line)
        response = json.loads(line)
        self.assertEqual(response["id"], self.sequence)
        return response

    def call(self, name, failed=False, **kwargs):
        response = self.rpc("tools/call", name=name, arguments=kwargs)["result"]
        self.assertIs(response["isError"], failed, response)
        body = response["structuredContent"]
        self.assertEqual(json.loads(response["content"][0]["text"]), body)
        return body

    def test_base_and_scope(self):
        self.start()
        self.assertEqual(self.connect(), {"health"})
        self.assertEqual(self.call("health"), self.api("/health")[1])
        self.assertEqual(self.rpc("tools/call", name="booking_status")["error"]["code"], -32602)
        self.assertEqual(self.rpc("run")["error"]["code"], -32601)
        self.close(self.client)
        self.connect("--booking", "fixture", "--allow", "join", "--ledger", self.root / "ledger")
        self.assertEqual(self.call("booking_status", True, id="other")["error"], "invalid_arguments")
        self.assertEqual(self.api("/api/booking", id="fixture", action="join")[0], 400)
        reply = self.call("waitlist_join", True, generation=0, request_key="test")
        self.assertEqual(reply["error"], "request_rejected_or_action_unavailable")
        self.assertEqual(self.rpc("tools/call", name="waitlist_accept")["error"]["code"], -32602)

    def test_real_waitlist_and_restart(self):
        self.start(True)
        args = ["--booking", "fixture", "--ledger", self.root / "ledger"]
        for action in ("join", "offer", "accept", "decline"):
            args += ["--allow", action]
        self.connect(*args)
        for generation, decision in enumerate(("decline", "accept")):
            self.call("waitlist_join", generation=generation, request_key=f"join-{generation}")
            req = dict(generation=generation, slot=9, request_key=f"offer-{generation}")
            original = self.call("waitlist_offer", **req)
            stale = self.api("/api/booking", id="fixture", action="accept", slot=9, generation=generation)
            self.assertEqual(stale[0], 400)
            self.assertEqual(self.call("booking_status")["offer"], 9)
            self.assertEqual(original["slot"], 14)
            self.close(self.client)
            self.connect(*args)
            self.assertEqual(original, self.call("waitlist_offer", **req))
            self.assertEqual(
                self.call("waitlist_offer", True, **dict(req, slot=10))["error"], "request_key_conflict"
            )
            self.assertEqual(
                self.call(
                    "waitlist_accept", True, slot=9, generation=generation, request_key=f"stale-{generation}"
                )["error"],
                "stale_generation",
            )
            for _ in range(60):
                status = self.call("booking_status")
                if status["attempts"] >= 2 * (generation + 1):
                    break
                time.sleep(0.04)
            self.assertEqual(status["notices"], generation + 1)
            self.assertEqual(status["attempts"], 2 * (generation + 1))
            status = self.call(
                "waitlist_" + decision, request_key=decision, generation=generation + 1, slot=9
            )
            self.assertEqual(status["slot"], 14 if decision == "decline" else 9)
            actual = self.api("/api/booking", id="fixture", action="status")[1]
            del actual["id"]
            self.assertEqual(status, actual)

    def test_order_retry(self):
        app = self.start()
        self.connect("--order", "one", "--cart", "1", "3", "--ledger", self.root / "ledger")
        args = dict(items=[1, 3], request_key="sale")
        self.assertEqual(
            self.call("checkout", True, items=[True, 3], request_key="bad")["error"], "cart_out_of_scope"
        )
        result = self.call("checkout", **args)
        self.assertEqual(result, self.call("checkout", **args))
        self.assertEqual(result, self.api("/api/checkout", id="one", items=[1, 3])[1])
        self.assertEqual(result["result"], 204)
        with contextlib.closing(sqlite3.connect(str(self.db) + ".pay")) as db:
            self.assertEqual(db.execute("select count(*) from charges").fetchone()[0], 1)
        self.stop(app)
        lost = dict(items=[1, 3], request_key="lost")
        self.assertEqual(self.call("checkout", True, **lost)["error"], "unconfirmed")
        self.start()
        self.assertEqual(self.call("checkout", True, **lost)["error"], "unconfirmed")
