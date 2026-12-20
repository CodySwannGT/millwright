"""Controller receipts, timing unions, and denominator integrity."""

from hashlib import sha256
import json
import time
import unittest

from helper import Factory
from test_control import patch, repo


class Outcomes(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.f("project.create", id="garden")
        self.at = int(time.time()) - 1200

    def test_deployment_and_late_restoration(self):
        f, at = self.f, self.at
        data = dict(
            project="garden",
            service="search",
            deployment="one",
            committed=at - 90,
            deployed=at,
            failed=True,
            rework=False,
            incident=at + 10,
            proof=sha256(b"initial").hexdigest(),
        )
        self.assertEqual(f.fail("metrics.deployment", environment="preview", **data), "production_required")
        f("metrics.deployment", environment="production", **data)

        def query(metric):
            return f("metrics.query", project="garden", metric="service." + metric)["stats"]

        self.assertIsNone(query("recovery_seconds")["total"])
        self.assertEqual(query("lead_seconds")["total"], 90)
        self.assertEqual(query("failed")["mean"], 1)
        data.update(
            previous=data["proof"], revision=2, restored=at + 100, proof=sha256(b"restored").hexdigest()
        )
        a = f("metrics.deployment", environment="production", **data)
        self.assertEqual(f("metrics.deployment", environment="production", **data), a)
        self.assertEqual(query("deployment")["count"], 1)
        self.assertEqual(query("recovery_seconds")["total"], 90)
        self.assertEqual(query("rework")["mean"], 0)

    def test_reconcile_and_unallocated(self):
        f = self.f
        scope = dict(provider="ci", period="2026-12")

        def evidence(name, amount):
            return dict(
                project="garden",
                metric="billing." + name + "_usd",
                id=name,
                at=self.at,
                amount=amount,
                tags=scope,
            )

        f(
            "metrics.record",
            project="garden",
            source="billing",
            events=[evidence("total", 2.1), evidence("direct", 0.9), evidence("allocated", 1.1)],
        )
        partial = f("metrics.reconcile", project="garden", **scope)
        self.assertFalse(partial["complete"])
        self.assertEqual(partial["difference_usd"], 0.1)
        f("metrics.record", project="garden", source="billing", events=[evidence("unassigned", 0.1)])
        result = f("metrics.reconcile", project="garden", **scope)
        self.assertTrue(result["complete"])
        self.assertFalse(result["fully_attributed"])

    def test_overlap_and_unobserved_idle(self):
        f, t = self.f, self.at
        ticket = f("ticket.submit", project="garden", title="Offline", scope=["app/**"], acceptance=["Tests"])
        episode = dict(
            project="garden",
            ticket=ticket["id"],
            slot="one",
            id="first",
            wait=[[t, t + 600], [t + 300, t + 900]],
            idle=[[t, t + 120]],
            reused=[[t + 120, t + 905]],
        )
        self.assertEqual(
            f("metrics.intervals", **episode)["intervals"],
            {
                "ticket.external_seconds": 900,
                "worker.blocked_seconds": 120,
                "worker.reuse_seconds": 780,
                "worker.unassigned_seconds": 0,
            },
        )
        episode["id"] = "second"
        episode["idle"] = [[t, t + 121]]
        self.assertEqual(f.fail("metrics.intervals", **episode), "conflicting_intervals")
        episode["idle"] = []
        second = f("metrics.intervals", **episode)["intervals"]
        self.assertIsNone(second["worker.blocked_seconds"])
        self.assertEqual(second["worker.unassigned_seconds"], 120)

    def test_score_maturity_and_independent_evidence(self):
        f = self.f
        self.assertIsNone(f("metrics.score", project="garden", window=60)["outcomes_per_slot_hour"])
        source = f.home / "docs"
        repo(source, {"note": "first\n"})
        f("project.adopt", id="private", repos={"site": str(source)}, policy={"static_only": True})
        task = f(
            "ticket.submit",
            project="private",
            title="Small",
            scope=["site/note"],
            authorized=True,
            acceptance=["changed"],
            verification={"changed": {"path": "site/note", "equals": "last\n"}},
            edits=[patch("note", "first\n", "last\n")],
        )
        finished = f("run", ticket=task["id"])
        self.assertEqual(finished["state"], "completed")
        review = dict(project="private", window=1, basis="review")
        self.assertFalse(f("metrics.score", **review)["complete"])
        identity = sha256(
            json.dumps(["private", task["id"], "review"], separators=(",", ":")).encode()
        ).hexdigest()
        accepted = dict(
            project="private",
            metric="outcome.accepted",
            id=identity,
            at=int(time.time()),
            amount=1,
            tags={
                "ticket": task["id"],
                "attempt": finished["last_attempt"],
                "class": "review",
                "proof": "a" * 64,
            },
        )
        self.assertEqual(
            f.fail(
                "metrics.record", project="private", source="operator", events=[dict(accepted, at=self.at)]
            ),
            "invalid_disposition",
        )
        f("metrics.record", project="private", source="operator", events=[accepted])
        waiting = f("metrics.score", project="private", window=120)
        self.assertEqual(waiting["observation_pending"], 1)
        self.assertIsNone(waiting["outcomes_per_slot_hour"])
        time.sleep(1.1)
        settled = f("metrics.score", project="private", window=1)
        self.assertTrue(settled["complete"], settled)
        self.assertEqual(settled["acceptance_per_start"], 1)
        self.assertEqual(settled["outcomes_per_slot_hour"], 3600 / settled["slot_seconds"])
        self.assertEqual(f("metrics.score", **review)["acceptance_per_start"], 1)
        old = f("metrics.query", project="private", metric="outcome.accepted")["samples"][0]
        corrected = dict(
            accepted,
            amount=0,
            revision=2,
            supersedes=old["hash"],
            tags=dict(accepted["tags"], proof="b" * 64),
        )
        f("metrics.record", project="private", source="operator", events=[corrected])
        self.assertEqual(f("metrics.score", **review)["acceptance_per_start"], 0)
        f("release.rollback", release=f("status", ticket=task["id"])["release"])
        self.assertEqual(f("metrics.score", project="private", window=1)["durable_verified"], 0)

    def test_timeline_clusters_jobs_by_repository_and_run(self):
        f, at = self.f, self.at
        events = []

        def job(repo, run, job_id, duration, end):
            tags = dict(
                repository=repo,
                run_id=run,
                attempt="1",
                job_id=job_id,
                conclusion="skipped" if duration is None else "success",
            )
            for k, amount in (("ci.job", 1), ("ci.job_seconds", duration)):
                if amount is not None:
                    events.append(
                        dict(project="garden", metric=k, id=job_id, at=end, amount=amount, tags=tags)
                    )

        job("1", "2", "3", 10, at + 10)
        job("1", "2", "4", 20, at + 25)
        job("1", "2", "5", None, at + 30)
        job("2", "2", "6", 50, at + 55)
        job("1", "7", "8", 90, at + 95)
        a = dict(repository="1", run_id="2", attempt="1")
        events.append(dict(project="garden", metric="ci.span_seconds", id="2", at=at + 30, amount=30, tags=a))
        f("metrics.record", project="garden", source="github-actions", events=events)
        t = f("metrics.timeline", project="garden", **a)
        self.assertEqual(
            (t["jobs"], t["summed_seconds"], t["observed_busy_seconds"], t["observed_peak_parallel"]),
            (3, 30, 25, 2),
        )
        self.assertIsNone(t["critical_path_seconds"])
        self.assertEqual(len({x["ref"] for x in t["entries"]}), 3)
        explanation = f("metrics.explain", project="garden", ref=t["entries"][0]["ref"])
        self.assertTrue(explanation["related"])
        self.assertTrue(all(r["at"] <= at + 30 for r in explanation["related"]))

    def test_fixed_bill_measured_occupied_idle_and_unknown(self):
        f = self.f
        ticket = f("ticket.submit", project="garden", title="Local", scope=["a/**"], acceptance=["Green"])
        base = dict(project="garden", provider="host", period="2026-11")
        allocation = dict(
            **base,
            host="one",
            at=self.at,
            fixed_usd=4,
            capacity=100,
            idle=10,
            usage={ticket["id"]: 65},
            proof="a" * 64,
        )
        result = f("metrics.allocate", **allocation)
        self.assertEqual(result["unknown_seconds"], 25)
        self.assertEqual(result["allocated_usd"], 2.6)
        self.assertEqual(result["unassigned_usd"], 1.4)
        self.assertEqual(f("metrics.allocate", **allocation), result)
        self.assertEqual(f.fail("metrics.allocate", **dict(allocation, idle=50)), "invalid_allocation")
        self.assertEqual(f.fail("metrics.allocate", **dict(allocation, fixed_usd=8)), "allocation_conflict")
        amount = dict(
            project="garden",
            metric="billing.total_usd",
            id="host",
            at=self.at,
            amount=4,
            tags=dict(provider="host", period="2026-11"),
        )
        for complete in (False, True):
            f("metrics.record", project="garden", source="billing", events=[amount], complete=complete)
            readback = f("metrics.reconcile", **base)
            self.assertEqual(readback["complete"], complete)
            self.assertFalse(readback["fully_attributed"])

    def test_client_score_uses_actual_slot_hours_and_distinct_authorities(self):
        first = self.f
        second = Factory()
        self.addCleanup(second.close)
        for f in (first, second):
            folder = f.home / "docs"
            repo(folder, {"note": "first\n"})
            f("project.adopt", id="deploy", repos={"site": str(folder)}, policy={"static_only": True})
            f(
                "ticket.submit",
                project="deploy",
                id="SAME",
                title="Small",
                scope=["site/note"],
                authorized=True,
                acceptance=["changed"],
                verification={"changed": {"path": "site/note", "equals": "last\n"}},
                edits=[patch("note", "first\n", "last\n")],
            )
            self.assertEqual(f("run", ticket="SAME")["state"], "completed")
        score = dict(project="deploy", scope="client", window=1)
        time.sleep(1.1)
        policy = dict(
            expected=0, project="deploy", metrics=first("metrics.catalog", project="deploy")["score_metrics"]
        )
        sender = first("metrics.identity")
        receiver = second("metrics.identity")["producer"]
        first("metrics.share", recipient=receiver, **policy)
        second("metrics.trust", **sender, **policy)
        self.assertIsNone(second("metrics.score", **score)["outcomes_per_slot_hour"])
        page = first("metrics.export", project="deploy", recipient=receiver)
        self.assertNotIn("SAME", str(page))
        second("metrics.import", project="deploy", envelope=page)
        result = second("metrics.score", **score)
        self.assertTrue(result["complete"], result)
        self.assertEqual(result["durable_verified"], 2)
        seconds = sum(f("metrics.score", project="deploy", window=1)["slot_seconds"] for f in (first, second))
        self.assertAlmostEqual(result["outcomes_per_slot_hour"], 7200 / seconds)
        second("metrics.trust", project="deploy", producer=sender["producer"], expected=2, enabled=False)
        self.assertIsNone(second("metrics.score", **score)["outcomes_per_slot_hour"])
