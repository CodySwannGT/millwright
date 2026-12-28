"""The capacity suggestion is read-only even when the evidence favours a trial."""
import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helper import Factory, BIN, ROOT
from test_control import repo

sys.path.insert(0, str(ROOT / "engine"))
try:
    import worker_capacity as capacity
    from core import Error
finally:
    sys.path.pop(0)


def observations():
    def arm(ms):
        return dict(accepted=2, cost_micros=120, first_ms=50, elapsed_ms=ms)
    return [dict(case=f"input-{i}", first=order, jobs=2, budget_micros=130, guards=True, regression=False,
                 one=arm(200), two=arm(150)) for i in range(4) for order in ("one", "two")]


class Capacity(unittest.TestCase):
    def test_measurement_refusals(self):
        rows = observations()
        self.assertEqual(capacity.compare(rows)["reason"], "measured_gain")
        for arm, key, value, reason in [
            ("two", "accepted", 1, "incomplete_results"),
            ("two", "first_ms", 60, "first_result_slower"),
            ("two", "elapsed_ms", 450, "weak_gain"),
            ("two", "cost_micros", 121, "higher_cost"),
            ("two", "cost_micros", 131, "over_budget"),
            (None, "budget_micros", 140, "unmatched_limits"),
            (None, "guards", False, "unsafe_comparison"),
            (None, "regression", True, "unsafe_comparison"),
        ]:
            altered = copy.deepcopy(rows)
            (altered[0][arm] if arm else altered[0])[key] = value
            self.assertEqual(capacity.compare(altered)["reason"], reason)
        self.assertEqual(capacity.compare(rows[:-1])["reason"], "insufficient_pairs")
        with self.assertRaisesRegex(Error, "duplicate_case"):
            capacity.compare(rows + rows)
        for invalid in (-1, False, 1.25):
            rows[0]["two"]["cost_micros"] = invalid
            with self.assertRaisesRegex(Error, "invalid_measurement"):
                capacity.compare(rows)

    def test_short_cases_cannot_hide_lower_throughput(self):
        for slow, candidate, reason in [
            (100000, 106000, "weak_total_gain"),  # 212 s becomes 218 s across both orders.
            (50000, 53000, "weak_total_gain"),
            (34000, 35001, "weak_total_gain"),
            (34000, 35000, "measured_gain"),
            (10000, 10600, "measured_gain"),
        ]:
            with self.subTest(slow=slow, candidate=candidate):
                rows = observations()
                for row in rows:
                    long = row["case"] == "input-3"
                    row["one"]["elapsed_ms"] = slow if long else 2000
                    row["two"]["elapsed_ms"] = candidate if long else 1000
                verdict = capacity.compare(rows)
                self.assertGreaterEqual(verdict["lower"], 0.05)
                self.assertEqual(verdict["reason"], reason)
                self.assertEqual(verdict["elapsed_ms"], [2*(6000+slow), 2*(3000+candidate)])
                self.assertEqual(verdict["accepted_per_arm"], 16)

    def test_transfer_preflight_includes_metadata(self):
        rows = [(None, 'app/é"scape', 0o755, None, 1)]
        chunks = capacity.worker_chunks
        spec = dict(version=1, files=[[rows[0][1], 1, "0"*64, True]], total=1,
                    part=chunks.PART, blocks=["0"*64])
        minimum = len(chunks.canonical(spec)) + 1
        with self.assertRaisesRegex(Error, "storage_budget"):
            chunks.preflight(rows, 1, minimum)
        self.assertEqual(chunks.preflight(rows, 1, minimum + 1), 1)
        with self.assertRaisesRegex(Error, "transfer_limit"):
            chunks.preflight([(None, "x"*210, 0o644, None, 0)] * 20000, 1, 10 << 20)

    def test_wait_budget_and_current_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = Factory(root / "controller")
            uuid = f("configure", slots=2)["uuid"]
            for name in ("one", "two"):
                invitation = root / ("invite" + name)
                f("invite", id=name, output=str(invitation), roles=["implementation"])
                for command in (["join", "--invitation", invitation], ["heartbeat"]):
                    subprocess.run([sys.executable, "-IB", ROOT / "scripts/worker.py", "--instance", uuid,
                                    "--local", BIN, "--credential", root / name, *command],
                                   env=dict(os.environ, MW_HOME=str(f.home)), check=True,
                                   capture_output=True, timeout=60)
                f("commission", worker=name)

            def job(label, approved=True):
                src = root / label
                repo(src, {"total": "1\n"})
                f("project.adopt", id=label, repos=dict(app=str(src)),
                  policy=dict(workers=["one","two"], worker_transfer_mib=12, checks=[
                      dict(id="demo", cwd="app", argv=["python3","-c","assert 1; print('done')"], cases=["done"])]))
                return f("ticket.submit", project=label, title=label, scope=["app/**"], authorized=approved,
                         acceptance=[label], verification={label: dict(path="app/total", equals="2\n")})

            first, second, denied = job("first"), job("second"), job("third", False)

            def check(item, **other):
                a = dict(ticket=item["id"], expected=item["rev"], primary="one", spare="two", mib=12)
                before = (f("audit.verify"), f("list", kind="reservation"))
                response = f("worker.capacity", **{**a, **other})
                self.assertTrue(response["preview"])
                self.assertFalse(response["authority"])
                self.assertEqual(before, (f("audit.verify"), f("list", kind="reservation")))
                return response

            self.assertEqual(check(second)["reason"], "no_worker_bottleneck")
            f("claim", worker="one", ticket=first["id"], expected=first["rev"])
            self.assertEqual(check(denied)["reason"], "authorization")
            self.assertEqual(check(second, expected=9999)["reason"], "stale_revision")
            initial = check(second)
            self.assertEqual(initial["reason"], "observe_again")
            sample = initial["sample"]
            study = dict(at=sample["at"], scope=sample["scope"], pairs=observations())
            self.assertEqual(check(second, prior=sample, study=study)["action"], "keep")
            prior = dict(sample, at=sample["at"]-61)
            self.assertEqual(check(second, prior=prior, study=study)["action"], "review_one_worker_trial")
            for field, value in (("scope", "other"), ("at", sample["at"]-86400)):
                self.assertEqual(check(second, prior=prior, study={**study, field:value})["action"], "keep")
            repeat = dict(op="worker.capacity", request="repeated", args=dict(
                ticket=second["id"], expected=second["rev"], primary="one", spare="two",
                mib=12, prior=prior, study=study))
            self.assertEqual(f.rpc(repeat)["result"]["action"], "review_one_worker_trial")
            f("worker.revoke", id="two")
            self.assertEqual(f.rpc(repeat)["result"]["action"], "keep")
            self.assertEqual(check(second, prior=prior, study=study)["action"], "keep")
