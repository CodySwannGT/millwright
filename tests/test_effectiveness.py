"""Exercise mutation evidence via public commands over disposable Git and Docker."""
from pathlib import Path
import tempfile
import unittest

from helper import Factory
from test_control import repo


class Effectiveness(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)

    def prepare(self, claim="Two items cost 203 cents", checks=("product", "browser")):
        task = self.f("ticket.submit", project="transit", title="Preserve checkout totals",
                      scope=["app/**"], acceptance=[claim], verification={claim: list(checks)}, authorized=True)
        self.args = dict(ticket=task["id"], attempt=self.f("claim", ticket=task["id"])["id"])
        self.root = Path(self.f("git.prepare", **self.args)["paths"]["app"])

    def verify(self):
        self.cid = self.f("git.commit", **self.args)["id"]
        return self.f("check.run", candidate=self.cid)

    def blocked(self, proof):
        self.assertFalse(proof["passed"])
        for op in ("git.land", "release.run"):
            self.assertEqual(self.f.fail(op, candidate=self.cid), "proof_required")
        self.assertFalse(self.f("release.list", project="transit"))

    def test_hollow_product(self):
        self.f("project.create", id="transit")
        self.prepare()
        unit = self.root / "test_app.py"
        original = unit.read_text()
        hollow = original.split("    def test_slot")[0]
        unit.write_text(hollow + "    def test_slot(self): pass\n    def test_order(self): pass\n")
        result = self.verify()
        self.blocked(result)
        check = result["tests"][0]
        self.assertEqual(check["state"], "inconclusive")
        self.assertEqual(check["observed"], 0)
        self.assertCountEqual(check["missing"], ["test_slot", "test_order"])
        self.assertEqual([row["outcome"] for row in check["controls"]], ["not_exercised"] * 2)
        # Matching names and two real assertions still do not establish the
        # missing behavior if one simply duplicates the other.
        unit.write_text(original.split("    def test_order")[0] + "    def test_order(self): self.test_slot()\n")
        swapped = self.verify()
        self.blocked(swapped)
        self.assertEqual(swapped["tests"][0]["missing"], ["test_order"])

    def test_controlled_price(self):
        self.f("project.create", id="transit")
        self.prepare()
        prices = self.root / "checkout.py"
        unit = self.root / "test_app.py"
        before, tests = prices.read_text(), unit.read_text()
        prices.write_text(before.replace("100+i", "101+i"))
        intact = self.verify()
        self.blocked(intact)
        self.assertIn("205 != 203", intact["tests"][0]["detail"])

        unit.write_text(tests.split("    def test_order")[0] + "    def test_order(self): pass\n")
        vacant = self.verify()
        self.blocked(vacant)
        self.assertEqual(vacant["tests"][0]["missing"], ["test_order"])

        # A local test can detect a change and still demand the wrong price.
        # Reject the altered stock before exposing it to the journey.
        unit.write_text(tests.replace("203", "205"))
        dirty = self.verify()
        self.blocked(dirty)
        self.assertEqual(dirty["tests"][0]["observed"], 2)
        self.assertEqual(dirty["reason"], "environment_unavailable")
        self.assertNotIn("integrated", dirty)
        self.assertEqual(self.f("mission.status", project="transit")["environment"]["reason"],
                         "environment_failed")

        # Restore the stock but overcharge at checkout. The independent HTTP
        # consumer must still reject a coordinated change to behavior and oracle.
        prices.write_text(before.replace("sum(row[1] for row in rows)", "sum(row[1]+1 for row in rows)"))
        changed = self.verify()
        self.blocked(changed)
        self.assertEqual(changed["tests"][0]["observed"], 2)
        self.assertEqual(changed["reason"], "journey_failed")
        self.assertIn("checkout total 203", changed["message"])

        prices.write_text(before)
        unit.write_text(tests.split("    def test_order")[0] + """
    def test_order(self):
        verify_total(self.db, 203)


def verify_total(db, expected):
    if checkout.checkout(db, 'trip', [1, 2]) != expected:
        raise ValueError("incorrect amount")
""")
        fixed = self.verify()
        self.assertTrue(fixed["passed"], fixed.get("message"))
        self.assertIn("checkout total 366", fixed["integrated"]["driver"])
        controls = {row["case"].split(".")[-1]: row for row in fixed["tests"][0]["controls"]}
        self.assertEqual(controls["test_order"]["detected"], "ValueError")
        self.assertEqual(controls["test_slot"]["field"], "slot")
        cached = self.f("check.run", candidate=self.cid)
        self.assertTrue(cached["cached"])
        self.assertEqual(fixed["tests"], cached["tests"])

    def test_external_suite(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "source"
        repo(path, {"fare.py": "def quote(units): return 71 * units\n"})
        rule = dict(id="tariff", cases=["test_total"], cwd="app", argv=["python3", "-m", "unittest"])
        self.f("project.adopt", id="transit", repos={"app": str(path)}, policy={"checks": [rule]})
        self.prepare("Eight units cost 568 cents", ["tariff"])
        test = self.root / "test_charge.py"
        header = "import fare, unittest\nclass Review(unittest.TestCase):\n    def test_total(self):\n"
        test.write_text(header + "        self.assertEqual(fixed(), 568)\n\ndef fixed(): return 568\n")
        local = self.verify()
        self.blocked(local)
        self.assertEqual(local["tests"][0]["controls"][0]["outcome"], "not_exercised")
        for body, outcome in [
            ("pass", "not_exercised"),
            ("fare.quote(8)\n        self.assertEqual(9, 9)", "survived"),
        ]:
            test.write_text(header + "        " + body + "\n")
            report = self.verify()
            self.blocked(report)
            self.assertEqual(report["tests"][0]["controls"][0]["outcome"], outcome)
        (self.root / "helper.py").write_text(
            "def compare(value):\n    if value != 568:\n        raise RuntimeError('unexpected amount')\n"
        )
        test.write_text(header + "        from helper import compare\n        compare(fare.quote(8))\n"
                        "    def test_optional(self): self.assertTrue(callable(fare.quote))\n")
        valid = self.verify()
        self.assertTrue(valid["passed"], valid.get("message"))
        check = valid["tests"][0]
        self.assertEqual(check["passed_cases"], ["test_charge.Review.test_total"])
        optional, control = check["controls"]
        self.assertEqual(optional["outcome"], "not_exercised")
        self.assertEqual((control["target"], control["detected"]), ("app.fare.quote", "RuntimeError"))
        self.assertEqual(self.f("git.land", candidate=self.cid)["verified_run"], valid["run"])

    def test_inline_control(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "ledger"
        repo(path, {"prices.py": "total = 93\n"})
        commands = [
            "import prices;print('probe')",
            "import prices;assert prices.total == 93;print('probe')",
            "import prices;assert 2 == 2;print('probe')",
            "import prices\nif False: assert prices.total == 0\nprint('probe')",
            "import prices; errors = [n for n in [prices.quote()] if n != 93]; assert not errors; print('probe')",
            "import prices; errors = [n for n in [prices.quote()] if n != 93]; errors.clear(); assert not errors; print('probe')",
            "import prices; report_case('probe', prices.quote() == 93)",
            "import prices; report_case('probe', prices.quote() > 0)",
        ]
        rules = [dict(id=str(i), cwd="app", argv=["python3", "-c", c], cases=["probe"])
                 for i, c in enumerate(commands)]
        self.f("project.adopt", id="transit", repos={"app": str(path)}, policy={"checks": rules})
        self.prepare("Prices total 93", ["1"])
        (self.root / "prices.py").write_text("total = 90 + 3\ndef quote(): return total\n")
        proof = self.verify()
        self.assertEqual([item["state"] for item in proof["tests"]],
                         ["passed", "passed", "inconclusive", "inconclusive",
                          "passed", "inconclusive", "passed", "inconclusive"])
        self.blocked(proof)

    def test_runtime_error_is_not_a_rejection(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "source"
        repo(path, {"fare.py": "def quote(units): return 71 * units\n"})
        rule = dict(id="tariff", cases=["test_total"], cwd="app", argv=["python3", "-m", "unittest"])
        self.f("project.adopt", id="transit", repos={"app": str(path)}, policy={"checks": [rule]})
        self.prepare("Eight units cost 568 cents", ["tariff"])
        test = self.root / "test_charge.py"
        header = "import fare, unittest\nclass Review(unittest.TestCase):\n    def test_total(self):\n"
        for body, expected in [
            ("{568: 'day'}[fare.quote(8)]", "KeyError"),
            ("with self.subTest(n=8):\n            {568: 9}.get(fare.quote(8)) + 1", "TypeError"),
        ]:
            test.write_text(header + "        " + body + "\n")
            proof = self.verify()
            self.blocked(proof)
            report, = proof["tests"][0]["controls"]
            self.assertEqual((report["outcome"], report["error"]), ("runtime_error", expected))
        for check in ("self.assertEqual(actual, 568)", "if actual != 568: raise TypeError('bad fare')"):
            test.write_text(header + "        with self.subTest(n=8):\n"
                            "            actual = fare.quote(8)\n            " + check + "\n")
            proof = self.verify()
            self.assertTrue(proof["passed"], proof)
            self.assertEqual(proof["tests"][0]["controls"][0]["outcome"], "detected")

    def test_side_effect(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "source"
        repo(path, {"receipt.py": "def write(path, amount): pass\n"})
        probe = ("import receipt, pathlib; p = pathlib.Path('output'); receipt.write(p, 203); "
                 "assert p.is_file() and p.read_text() == '203'; print('amount recorded')")
        rule = dict(id="receipt", cases=["amount recorded"], cwd="app", argv=["python3", "-c", probe])
        self.f("project.adopt", id="transit", repos={"app": str(path)}, policy={"checks": [rule]})
        self.prepare("Receipt records 203", ["receipt"])
        code = self.root / "receipt.py"
        code.write_text("def write(path, amount): path.write_text(str(amount + 1))\n")
        wrong = self.verify()
        self.blocked(wrong)
        self.assertEqual(wrong["tests"][0]["state"], "failed")
        code.write_text("def write(path, amount): path.write_text(str(amount))\n")
        fixed = self.verify()
        self.assertTrue(fixed["passed"])
        self.assertEqual(fixed["tests"][0]["passed_cases"], ["amount recorded"])
