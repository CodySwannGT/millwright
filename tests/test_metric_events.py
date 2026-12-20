"""Historical projection, independent check accounting, local timings and attribution."""

import json
import sqlite3
import sys
import time
import unittest
from types import SimpleNamespace

from helper import Factory, ROOT
from test_control import patch, repo

sys.path.insert(0, str(ROOT / "engine"))
try:
    import metric_events as events
    import metric_store as store
finally:
    sys.path.pop(0)


def project(db):
    db.row_factory = sqlite3.Row
    c = SimpleNamespace(db=db)
    result = {}
    for event in db.execute("SELECT * FROM events ORDER BY seq"):
        for row in events.facts(c, event):
            assert row["metric"] in events.METRICS
            assert bool(row["project"]) == (row["metric"] not in events.INSTALLATION)
            result.setdefault(row["metric"], {})[row["id"]] = row
    return {k: list(v.values()) for k, v in result.items()}


class History(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript((ROOT / "engine/schema.sql").read_text())

    def add(self, kind, key, stamp, **fields):
        self.db.execute(
            "insert into events(kind,id,at,data) values(?,?,?,?)",
            (kind, key, stamp, json.dumps({"body": dict(id=key, updated=stamp, **fields)})),
        )

    def test_elapsed_time_and_missing_clocks(self):
        self.add("system", "instance", 1, paused=False, slots=1)
        self.add("system", "instance", 2, paused=True, slots=1)
        self.add("system", "instance", 5, paused=True, slots=2)
        self.add("system", "instance", 7, paused=False, slots=2)
        for at, state, hold, auth, n in [
            (10, "submitted", False, False, 0),
            (15, "refined", False, True, 0),
            (16, "refined", True, True, 0),
            (17, "refined", False, True, 0),
            (20, "planning", False, True, 1),
            (19, "waiting", False, True, 1),
            (21, "ready", False, True, 1),
            (22, "planning", False, True, 2),
        ]:
            self.add(
                "ticket",
                "doc",
                at,
                project="garden",
                created=10,
                state=state,
                hold=hold,
                tries=n,
                authorized=auth,
                title="Private title",
                attempt="try" + str(n) if n else None,
            )
        a = project(self.db)
        self.assertEqual([f["amount"] for f in a["factory.pause_seconds"]], [5])
        self.assertEqual(a["factory.pause"][0]["tags"]["reason"], "unknown")
        self.assertEqual(a["queue.authorized_seconds"][0]["amount"], 5)
        self.assertEqual(a["ticket.hold_seconds"][0]["amount"], 1)
        self.assertEqual(a["ticket.authorized"][0]["at"], 15)
        self.assertEqual(a["queue.initial_seconds"][0]["amount"], 10)
        self.assertEqual([f["amount"] for f in a["ticket.stage_seconds"]], [5, 5, None, 2, 1])
        for metric in ("ticket.hold", "attempt.retry", "ticket.started"):
            self.assertEqual(len(a[metric]), 1)
        self.assertNotIn("Private", json.dumps(a))

    def test_incomplete_costs_separate_debits_and_actuals(self):
        fields = dict(
            project="docs",
            status="settled",
            elapsed=5,
            coverage="partial",
            equivalent=3,
            debit=dict(cash=1, compute=11),
            usage=dict(input=4),
        )
        self.add("reservation", "a", 20, at=15, **fields)
        self.add("reservation", "b", 21, at=22, **fields)
        m = project(self.db)
        self.assertEqual([r["amount"] for r in m["attempt.slot_seconds"]], [5, None])
        self.assertEqual([r["amount"] for r in m["usage.compute_seconds"]], [11, 11])
        for metric in ("cost.cash_usd", "cost.equivalent_usd", "usage.output_tokens"):
            self.assertEqual([r["amount"] for r in m[metric]], [None, None])

    def test_correction_revises_original_completion_only(self):
        fields = dict(project="docs", ticket="t", candidate="c")
        self.add("verification", "v", 2, **fields, passed=True, state="passed")
        self.add(
            "release", "r", 3, project="docs", manifest=dict(fields, run="v"), state="active", receipt=True
        )
        for at in (4, 7):
            self.add("ticket", "t", at, project="docs", state="completed", release="r", hold=at == 7)
        self.add("correction", "r", 8, project="docs", entries={})
        (before,) = project(self.db)["delivery.verified"]
        self.assertEqual((before["at"], before["amount"]), (4, 1))
        self.add("correction", "t", 9, project="docs", report="confirmed")
        self.assertEqual(project(self.db)["delivery.verified"], [dict(before, amount=0)])

    def test_protected_coverage_correction(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        self.db.row_factory = sqlite3.Row
        c = SimpleNamespace(db=self.db, instance="local")
        stamp = int(time.time()) - 100
        case = dict(case="tree", policy="frozen", findings=[1], defects=["issue"])

        def grade(rule, row, rev, covered_by=None):
            self.add(
                "quality_case",
                events.digest(["tree", rule]),
                stamp + rev,
                project="garden",
                row=row,
                rule=rule,
                covered_by=covered_by,
                rev=rev,
            )

        def uncovered():
            store.refresh(c, db, "grade")
            return db.execute("""SELECT amount FROM facts WHERE metric='quality.uncovered'
                   AND json_extract(tags,'$.rule')='optional'""").fetchone()[0]

        grade("required", case, 1)
        grade("optional", dict(case, covered=["issue"]), 1, "required")
        self.assertEqual(uncovered(), 0)
        grade("required", dict(case, defects=[]), 2)
        self.assertEqual(uncovered(), 1)

    def test_grading_and_controls(self):
        row = dict(case="source", policy="rules", findings=[{"path": "secret.py"}] * 2, defects=None)
        self.add("quality_case", "one", 1, project="garden", row=row, rule="lint")
        self.assertIsNone(project(self.db)["quality.false_positives"][0]["amount"])
        self.add(
            "quality_case",
            "one",
            4,
            project="garden",
            rule="lint",
            row=dict(row, defects=["secret.py"], review_seconds=12),
        )
        self.add(
            "verification",
            "run",
            8,
            project="garden",
            ticket="doc",
            candidate="rev",
            passed=False,
            state="failed",
            seconds=7,
            tests=[
                dict(rule="cached", cached=True, elapsed=500, state="passed"),
                dict(
                    rule="fresh",
                    elapsed=6,
                    state="failed",
                    detail="secret.py",
                    controls=[dict(outcome="detected", hits=1), dict(outcome="detected", hits=0)],
                ),
            ],
        )
        m = project(self.db)
        self.assertNotIn("secret.py", json.dumps(m))
        self.assertEqual([(f["amount"], f["at"]) for f in m["quality.false_positives"]], [(1, 1)])
        self.assertEqual(m["quality.review_seconds"][0]["amount"], 12)
        self.assertEqual([f["amount"] for f in m["check.seconds"]], [6])
        self.assertEqual([f["amount"] for f in m["check.cached"]], [1, 0])
        self.assertEqual([f["amount"] for f in m["control.detected"]], [1, 0])
        self.assertEqual(m["verification.passed"][0]["amount"], 0)

    def test_scoped_block_coverage_and_intervention(self):
        closed = dict(episode=7, category="decision", seconds=None, ended=9, outcome="cleared")
        for stamp in (10, 11):
            self.add("friction", "f", stamp, project="garden", ticket="doc", history=[closed])
        self.add(
            "friction",
            "f",
            12,
            project="garden",
            ticket="doc",
            history=[dict(closed, classification="necessary", evidence="Private text")],
        )
        self.add("question", "q", 10, project="garden", state="pending", question="Private text")
        self.add("question", "q", 12, project="garden", state="pending", question="Private text")
        self.add("question", "q", 17, project="garden", state="answered", respondent_kind="human")
        self.add("question", "q", 18, project="garden", state="answered", respondent_kind="human")
        m = project(self.db)
        self.assertNotIn("Private", json.dumps(m))
        (block,) = m["queue.block_seconds"]
        self.assertEqual(
            (block["at"], block["amount"], block["tags"]["classification"]), (9, None, "necessary")
        )
        (response,) = m["intervention.wait_seconds"]
        self.assertEqual((response["amount"], response["tags"]["respondent"]), (7, "human"))

    def test_unsupported_journal_data_is_never_decoded(self):
        self.assertEqual(list(events.facts(None, {"kind": "grant"})), [])
        self.add("ticket", "doc", 1, deleted=True)
        self.assertEqual(project(self.db), {})


class ObservedWork(unittest.TestCase):
    def test_checkpoint_and_slot_handoff(self):
        f = Factory()
        self.addCleanup(f.close)
        source = f.home / "source"
        repo(source, {"note": "first\n"})
        f("project.adopt", id="docs", repos={"site": str(source)}, policy={"static_only": True})
        t = f(
            "ticket.submit",
            project="docs",
            title="Checkpoint",
            scope=["site/note"],
            authorized=True,
            acceptance=["A restored workspace"],
            verification={"A restored workspace": {"path": "site/note", "equals": "first\n"}},
        )
        attempt = f("run", ticket=t["id"], until="planning")["attempt"]
        workspace = f("record", kind="workspace", id=attempt)
        wait = dict(
            project="docs", repo="site", commit=workspace["bases"]["site"], run="7", number=1, check="lint"
        )
        f("suspend", attempt=attempt, fence=f("record", kind="attempt", id=attempt)["fence"], wait=wait)
        f("callback", **wait, result="success")
        f("recover")
        next_attempt = f("run", ticket=t["id"], until="planning")["attempt"]
        for name, expected in (
            ("checkpoint", attempt),
            ("resumed", next_attempt),
            ("restore_seconds", next_attempt),
        ):
            query = f("metrics.query", project="docs", metric="ticket." + name, filters={"attempt": expected})
            self.assertEqual(query["stats"]["observed"], 1)

    def test_real_timing_repricing_and_rollback(self):
        f = Factory()
        self.addCleanup(f.close)
        source = f.home / "source"
        repo(source, {"note": "first\n"})
        f("project.adopt", id="docs", repos={"site": str(source)}, policy={"static_only": True})
        f(
            "cost.policy",
            id="docs",
            prices={"patch": dict(input=5, output=10, source="test", date="2026-01-01")},
        )
        task = f(
            "ticket.submit",
            project="docs",
            title="Private title",
            scope=["site/note"],
            authorized=True,
            acceptance=["Private acceptance"],
            verification={"Private acceptance": {"path": "site/note", "equals": "last\n"}},
            edits=[patch("note", "first\n", "last\n")],
        )
        finished = f("run", ticket=task["id"])
        self.assertEqual(finished["state"], "completed", finished)
        db = sqlite3.connect((f.home / "state.db").as_uri() + "?mode=ro", uri=True)
        self.addCleanup(db.close)
        before = project(db)
        (verified,) = before["delivery.verified"]
        self.assertEqual(verified["amount"], 1)
        f("pause", reason="maintenance")
        f("resume")
        f("pause", reason="emergency")
        f("resume")
        self.assertEqual(f("metrics.stops")["emergencies_per_100_starts"], 100)
        f("pause")
        f("resume")
        self.assertIsNone(f("metrics.stops")["emergencies_per_100_starts"])
        self.assertGreater(before["worker.launch_seconds"][0]["amount"], 0)
        self.assertGreater(before["worker.assignment_bytes"][0]["amount"], 0)
        self.assertGreater(before["worker.checkout_seconds"][0]["amount"], 0)
        self.assertTrue(before["verification.passed"][0]["tags"]["tree"])
        self.assertNotIn("Private", json.dumps(before))
        self.assertEqual(before["cost.equivalent_usd"][0]["amount"], 0)
        f(
            "cost.usage",
            attempt=finished["last_attempt"],
            source="receipt",
            usage=dict(model="patch", input=120000, output=0),
        )
        f(
            "cost.usage",
            attempt=finished["last_attempt"],
            source="corrected",
            usage=dict(model="patch", input=100000, output=0, replaces="receipt"),
        )
        f("release.rollback", release=finished["release"])
        after = project(db)
        self.assertEqual([x["amount"] for x in after["cost.equivalent_usd"]], [0.5])
        self.assertEqual([x["amount"] for x in after["usage.input_tokens"]], [100000])
        self.assertEqual(after["delivery.verified"], [dict(verified, amount=0)])
        self.assertEqual(after["delivery.escape"][0]["tags"]["ticket"], task["id"])
        self.assertEqual(after, project(db))

    def test_scheduler_capacity_and_pause(self):
        f = Factory()
        self.addCleanup(f.close)
        f("pause", reason="maintenance")
        f("resume")
        for job in ("first", "second"):
            for stage in ("expected", "started", "empty"):
                f("schedule.record", id=job, stage=stage, due=int(time.time()))
        db = sqlite3.connect((f.home / "state.db").as_uri() + "?mode=ro", uri=True)
        self.addCleanup(db.close)
        result = project(db)
        (free,) = result["host.free_bytes"]
        self.assertGreater(free["amount"], 0)
        self.assertEqual(result["factory.pause_seconds"][0]["tags"]["reason"], "maintenance")
        self.assertNotIn("delivery.verified", result)
