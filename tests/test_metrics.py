"""Two real controllers, local replay, bounded query and project-scoped tools."""

import copy
import sqlite3
from contextlib import closing
import time
import unittest

from helper import Factory
import test_quality_mcp


class Observations(unittest.TestCase):
    def setup_project(self):
        f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="garden")
        return f

    def setUp(self):
        self.f = self.setup_project()
        self.at = int(time.time()) - 100
        self.fact = dict(
            project="garden",
            metric="ci.job_seconds",
            id="job-1",
            amount=5,
            at=self.at,
            tags={"repository": "123", "runner": "linux"},
        )

    def record(self, *facts, target=None, complete=True):
        return (target or self.f)(
            "metrics.record", project="garden", source="github-actions", events=list(facts), complete=complete
        )

    def query(self, target=None, **opts):
        return (target or self.f)("metrics.query", project="garden", metric=self.fact["metric"], **opts)

    def test_improvement_preserves_rare_outcomes(self):
        f = self.f
        miss = dict(project="garden", metric="intervention.missed", id="miss", amount=1, at=self.at, tags={})
        f("metrics.record", project="garden", source="operator", events=[miss])
        self.record(*(dict(self.fact, id=f"job-{i}", at=self.at + 1, amount=9000) for i in range(500)))
        result = f("improvement.next", project="garden")
        self.assertTrue(result["bounded_sample"])
        first = result["signals"][0]
        self.assertEqual(first["metric"], "intervention.missed")
        self.assertEqual(first["unit"], "count")
        self.assertFalse(first["bounded_sample"])
        proof = f("metrics.explain", project="garden", ref=first["ref"])["observation"]
        self.assertEqual(proof["amount"], 1)
        jobs = next(g for g in result["signals"] if g["metric"] == "ci.job_seconds")
        self.assertEqual((jobs["observed"], jobs["unit"], jobs["bounded_sample"]), (50, "seconds", True))
        recent = f("improvement.next", project="garden", since=self.at + 1)
        self.assertNotIn("intervention.missed", {s["metric"] for s in recent["signals"]})
        correction = dict(miss, revision=2, supersedes=proof["hash"], amount=None)
        f("metrics.record", project="garden", source="operator", events=[correction])
        updated = f("improvement.next", project="garden")["signals"]
        self.assertNotEqual(updated[0]["metric"], "intervention.missed")
        self.assertIsNone(next(s["extreme"] for s in updated if s["metric"] == "intervention.missed"))

    def test_replay_correction_and_invalid_scope(self):
        f = self.f
        self.assertEqual(self.record(self.fact)["accepted"], 1)
        self.assertEqual(self.record(self.fact)["duplicates"], 1)
        first = self.query()
        change = dict(self.fact, amount=17)
        self.assertEqual(
            f.fail("metrics.record", project="garden", source="github-actions", events=[change]),
            "metric_conflict",
        )
        change.update(revision=2, supersedes=first["samples"][0]["hash"])
        self.assertEqual(self.record(change)["accepted"], 1)
        self.assertEqual(self.query()["stats"]["total"], 17)
        self.assertEqual(
            f.fail("metrics.record", project="garden", source="github-actions", events=[self.fact]),
            "metric_conflict",
        )
        for bad in (
            dict(project="outside"),
            dict(metric="delivery.verified"),
            dict(tags={"text": "private"}),
            dict(amount=-1),
            dict(amount=False),
            dict(at=self.at + 3600),
            dict(content="body"),
        ):
            self.assertFalse(
                f.rpc(
                    dict(
                        op="metrics.record",
                        args=dict(project="garden", source="github-actions", events=[dict(self.fact, **bad)]),
                    )
                )["ok"]
            )
        (f.home / "observations.sqlite").unlink()
        self.assertEqual(self.query()["stats"]["total"], 17)
        self.assertEqual(
            f("metrics.explain", project="garden", ref=first["samples"][0]["ref"])["observation"]["revision"],
            2,
        )
        self.assertGreater(f("audit.verify")["count"], 0)

    def test_group_window_coverage_and_readiness(self):
        f = self.f
        need = dict(kind="measurement", id=self.fact["metric"], min_sample=2, freshness=300)
        f("mission.set", project="garden", id="queue", title="Measure runners", needs=[need])

        def state():
            return f("mission.status", project="garden", id="queue")["state"]

        self.assertEqual(state(), "unknown")
        self.record(self.fact, complete=False)
        self.assertEqual(state(), "partial")
        new = dict(self.fact, id="job-2", amount=7, at=self.at + 20)
        self.record(new)
        self.assertEqual(state(), "ready")
        (group,) = self.query(group_by="runner")["groups"]
        self.assertEqual((group["value"], group["p50"], group["p95"]), ("linux", 5, 7))
        comp = f(
            "metrics.compare",
            project="garden",
            metric=self.fact["metric"],
            since=self.at,
            split=self.at + 10,
            until=self.at + 30,
        )
        self.assertEqual(comp["difference"], 2)
        self.assertIsNone(comp["causal_effect"])
        self.record(dict(new, id="job-3", amount=None))
        self.assertEqual(state(), "partial")
        self.assertEqual(self.query()["stats"]["missing"], 1)
        self.assertEqual(self.query(limit=1)["next_offset"], 1)
        self.assertEqual(self.query(filters={"runner": "absent"})["stats"]["total"], None)

    def pair(self, f, g):
        peer = f("metrics.identity")
        dest = g("metrics.identity")["producer"]
        policy = dict(project="garden", expected=0, metrics=[self.fact["metric"]])
        f("metrics.share", recipient=dest, **policy)
        g("metrics.trust", source="factory", **peer, **policy)
        return dest, peer["producer"]

    def test_two_installations_page_dedup_and_revocation(self):
        g = self.setup_project()
        dest, sender = self.pair(self.f, g)
        self.record(self.fact)
        self.record(self.fact, target=g)
        mission = dict(project="garden", id="client")
        need = dict(
            kind="measurement",
            id="ci.job_seconds",
            scope="client",
            unit="seconds",
            filters=dict(repository="123"),
            producers=[sender],
        )
        g("mission.set", **mission, title="Collect comparable observations", needs=[need])
        self.assertEqual(g("mission.status", **mission)["state"], "partial")
        self.assertIn("participant_incomplete", self.query(g, scope="client")["gaps"])
        page = self.f("metrics.export", project="garden", recipient=dest)
        self.assertEqual(page, self.f("metrics.export", project="garden", recipient=dest))
        bad = copy.deepcopy(page)
        bad["payload"]["events"][0]["amount"] += 1
        self.assertEqual(g.fail("metrics.import", project="garden", envelope=bad), "invalid_signature")
        ack = g("metrics.import", project="garden", envelope=page)
        self.assertEqual(g("metrics.import", project="garden", envelope=page)["accepted"], 0)
        result = self.query(g, scope="client")
        self.assertTrue(result["complete"], result)
        self.assertEqual(g("mission.status", **mission)["state"], "ready")
        self.assertEqual((result["duplicates"], result["stats"]["total"]), (1, 5))
        self.record(dict(self.fact, id="job-2", amount=11))
        second = self.f("metrics.export", project="garden", recipient=dest, ack=ack["ack"])
        self.assertEqual(len(second["payload"]["events"]), 1)
        g("metrics.import", project="garden", envelope=second)
        self.assertEqual(g.fail("metrics.import", project="garden", envelope=page), "metric_sequence")
        self.assertEqual(self.query(g, scope="client")["stats"]["total"], 16)
        self.assertEqual(self.query(g)["stats"]["total"], 5)
        g("metrics.trust", project="garden", producer=sender, enabled=False, expected=3)
        self.assertEqual(g.fail("metrics.import", project="garden", envelope=second), "metric_scope")
        self.assertIn("no_participants", self.query(g, scope="client")["gaps"])
        self.assertEqual(g("mission.status", **mission)["state"], "blocked")

    def test_conflicting_provider_records_do_not_create_win(self):
        g = self.setup_project()
        dest, _ = self.pair(self.f, g)
        self.record(self.fact)
        self.record(dict(self.fact, amount=7), target=g)
        g(
            "metrics.import",
            project="garden",
            envelope=self.f("metrics.export", project="garden", recipient=dest),
        )
        data = self.query(g, scope="client")
        self.assertFalse(data["complete"])
        self.assertEqual(data["conflicts"], 1)
        self.assertIsNone(data["stats"]["mean"])

    def test_projection_and_mcp(self):
        f = self.f
        self.record(self.fact)
        f("project.create", id="other")
        self.assertEqual(f.fail("metrics.query", project="other", metric="factory.pause"), "metric_scope")
        calls = [
            ("tools/call", dict(name=name, arguments=args))
            for name, args in (
                ("metrics_catalog", {}),
                ("metrics_query", dict(metric="ci.job_seconds")),
                ("metrics_query", dict(project="other", metric="ci.job_seconds")),
                ("metrics_query", dict(scope="client", metric="ci.job_seconds")),
                ("improvement_next", {}),
                ("metrics_record", {}),
            )
        ]
        audit = f("audit.verify")
        by_id = test_quality_mcp.QualityTools().exchange(f, calls)
        replies = [by_id[i] for i in range(3, 9)]
        self.assertEqual(len(replies), 6)
        self.assertIn("ci.job_seconds", replies[0]["result"]["structuredContent"]["measures"])
        self.assertEqual(replies[1]["result"]["structuredContent"]["stats"]["total"], 5)
        for idx in (2, 3):
            self.assertTrue(replies[idx]["result"]["isError"])
        self.assertFalse(replies[4]["result"]["structuredContent"]["grants_execution"])
        self.assertEqual(replies[5]["error"]["code"], -32602)
        self.assertEqual(f("audit.verify"), audit)
        with closing(sqlite3.connect(f.home / "observations.sqlite")) as db, db:
            db.execute("UPDATE cursor SET head='invalid'")
        self.assertEqual(self.query()["stats"]["count"], 1)

    def test_signed_pages_and_provider_metadata_conflict(self):
        f, g = self.f, self.setup_project()
        dest, sender = self.pair(f, g)
        self.record(*[dict(self.fact, id="item-" + str(k)) for k in range(500)])
        self.record(self.fact)
        self.record(dict(self.fact, tags=dict(repository="123", runner="another")), target=g)
        first = f("metrics.export", project="garden", recipient=dest)
        self.assertFalse(first["payload"]["complete"])
        self.assertEqual(len(first["payload"]["events"]), 500)
        self.assertNotIn("linux", str(first))
        ack = g("metrics.import", project="garden", envelope=first)
        self.assertIn("participant_incomplete", self.query(g, scope="client")["gaps"])
        second = f("metrics.export", project="garden", recipient=dest, ack=ack["ack"])
        self.assertTrue(second["payload"]["complete"])
        g("metrics.import", project="garden", envelope=second)
        read = self.query(g, scope="client")
        self.assertEqual((read["stats"]["observed"], read["conflicts"]), (500, 1))
        self.assertFalse(read["complete"])
        g("metrics.trust", project="garden", producer=sender, enabled=False, expected=3)
        g(
            "metrics.trust",
            project="garden",
            **f("metrics.identity"),
            metrics=[self.fact["metric"]],
            expected=4,
        )
        self.assertIn("participant_incomplete", self.query(g, scope="client")["gaps"])

    def test_otlp_identity_and_pressure(self):
        f = self.f
        for complete in (False, True):
            self.record(self.fact, complete=complete)
            data = f("metrics.otlp", project="garden", metric=self.fact["metric"])
            points = data["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
            self.assertEqual(len(points), 4 if complete else 2)
            self.assertNotIn("garden", str(points))
            self.assertNotIn("linux", str(points))
            self.assertTrue(all(x["name"].startswith("millwright.ci.") for x in points))
        path = f.home / "observations.sqlite"
        path.rename(f.home / "original.sqlite")
        path.symlink_to(f.home / "original.sqlite")
        self.assertFalse(f("metrics.scan")["complete"])
        self.assertEqual(f("tick")["state"], "idle")
        path.unlink()
        self.assertEqual(self.query()["stats"]["observed"], 1)

    def test_multislice_checkpoint_and_compaction(self):
        import sys
        from helper import ROOT
        from types import SimpleNamespace

        sys.path.insert(0, str(ROOT / "engine"))
        try:
            import metric_store as store
            import metric_events
        finally:
            sys.path.pop(0)
        self.assertIn("verification", metric_events.KINDS)
        source = sqlite3.connect(":memory:")
        db = sqlite3.connect(":memory:")
        for conn in (source, db):
            self.addCleanup(conn.close)
            conn.row_factory = sqlite3.Row
        source.executescript((ROOT / "engine/schema.sql").read_text())
        db.executescript(store.SCHEMA)
        import json

        def write(count):
            body = dict(
                project="garden",
                ticket="one",
                passed=True,
                state="passed",
                seconds=25,
                tests=[dict(state="passed", elapsed=1) for _ in range(count)],
            )
            source.execute(
                "INSERT INTO events(kind,id,at,data,hash) VALUES(?,?,?,?,?)",
                ("verification", "one", self.at, json.dumps({"body": body}), str(count)),
            )

        c = SimpleNamespace(db=source, instance="local")
        write(375)
        first = store.refresh(c, db, "one")
        self.assertEqual(first["projected"], 500)
        self.assertFalse(first["complete"])
        db.commit()
        store.refresh(c, db, "one")
        db.rollback()
        for _ in range(5):
            state = store.refresh(c, db, "one")
            db.commit()
            if state["complete"]:
                break
        self.assertTrue(state["complete"])
        self.assertEqual(db.execute("SELECT count(*) FROM facts").fetchone()[0], 1127)
        while store.prune(db, self.at + store.DETAIL + 1):
            pass
        self.assertEqual(db.execute("SELECT sum(n) FROM daily").fetchone()[0], 1127)
        fact = dict(project="garden", metric="verification.seconds", id="x", tags={}, amount=55, at=self.at)
        store.materialize(db, "", "controller", fact, 2, 2)
        store.prune(db, self.at + store.DETAIL + 1)
        self.assertLess(
            db.execute("SELECT n FROM daily WHERE metric='verification.seconds'").fetchone()[0], 0
        )
        store.prune(db, self.at + store.SUMMARY + store.DAY)
        self.assertEqual(db.execute("SELECT count(*) FROM daily").fetchone()[0], 0)

    def test_conflicting_observers_across_split(self):
        g = self.setup_project()
        dest, _ = self.pair(self.f, g)
        self.record(self.fact)
        self.record(dict(self.fact, at=self.at + 20, amount=100), target=g)
        g(
            "metrics.import",
            project="garden",
            envelope=self.f("metrics.export", project="garden", recipient=dest),
        )
        report = g(
            "metrics.compare",
            project="garden",
            metric="ci.job_seconds",
            scope="client",
            since=self.at,
            split=self.at + 10,
            until=self.at + 30,
        )
        self.assertFalse(report["comparable"])
        self.assertIsNone(report["difference"])
        for side in ("before", "after"):
            self.assertIn("conflicting_observations", report[side]["gaps"])

    def test_key_custody_after_loss(self):
        f = self.f
        pin = f("metrics.identity")
        key = f.home / "keys/observations.pem"
        safe = key.with_suffix(".saved")
        key.rename(safe)
        self.assertEqual(f.fail("metrics.identity"), "restore_observation_key")
        self.assertFalse(key.exists())
        safe.rename(key)
        self.assertEqual(f("metrics.identity"), pin)

    def test_backfill_compacts_before_reaching_page_limit(self):
        import json
        import sys
        from types import SimpleNamespace
        from helper import ROOT

        sys.path.insert(0, str(ROOT / "engine"))
        try:
            import metric_store as store
            import metric_events
        finally:
            sys.path.pop(0)
        self.assertIn("verification", metric_events.KINDS)
        source = sqlite3.connect(":memory:")
        db = sqlite3.connect(":memory:")
        for conn in (source, db):
            self.addCleanup(conn.close)
            conn.row_factory = sqlite3.Row
        source.executescript((ROOT / "engine/schema.sql").read_text())
        db.executescript(store.SCHEMA)
        db.execute("PRAGMA max_page_count=640")
        for seq in range(36):
            body = dict(
                project="garden",
                ticket="one",
                passed=True,
                state="passed",
                seconds=25,
                tests=[dict(rule="policy", state="passed", elapsed=1) for _ in range(100)],
            )
            source.execute(
                "INSERT INTO events(kind,id,at,data,hash) VALUES(?,?,?,?,?)",
                ("verification", str(seq), self.at + seq, json.dumps({"body": body}), str(seq)),
            )
        c = SimpleNamespace(db=source, instance="local")
        for _ in range(120):
            state = store.refresh(c, db, "one")
            db.commit()
            if state["complete"]:
                break
        self.assertTrue(state["complete"])
        self.assertTrue(state["truncated"])
        self.assertLessEqual(state["bytes"], 640 * 4096)
        self.assertEqual(db.execute("SELECT max(at) FROM facts").fetchone()[0], self.at + 35)

    def test_signed_late_receipt_acknowledges_gap_and_resumes(self):
        import sys
        from helper import ROOT

        sys.path.insert(0, str(ROOT / "engine"))
        try:
            from metric_exchange import sign_key
        finally:
            sys.path.pop(0)
        f, g = self.f, self.setup_project()
        dest, _ = self.pair(f, g)
        self.record(self.fact)
        envelope = f("metrics.export", project="garden", recipient=dest)
        payload = envelope["payload"]
        payload["events"][0]["at"] -= 31 * 86400
        # The sender and signed time are authentic even though delivery is delayed.
        payload["at"] -= 29 * 86400
        key = f.home / "keys/observations.pem"
        receipt = g("metrics.import", project="garden", envelope=sign_key(key, payload))
        self.assertEqual(receipt["expired"], 1)
        self.assertFalse(receipt["complete"])
        self.assertIn("participant_incomplete", self.query(g, scope="client")["gaps"])
        payload.update(prior=receipt["ack"], sequence=2, at=int(time.time()))
        payload["events"][0].update(at=self.at, id="another-job")
        g("metrics.import", project="garden", envelope=sign_key(key, payload))
        read = self.query(g, scope="client")
        self.assertTrue(read["complete"])
        self.assertEqual(read["stats"]["observed"], 1)
