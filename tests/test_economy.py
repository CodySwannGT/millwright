"""Operator-facing exercises. Requires Docker and Playwright. All inference is offline."""

import time
import unittest

from helper import Factory


def pairs(old=(1, 1.2), new=(1.8,), broken=False):
    result = []
    for case in range(5):
        for i in range(2):

            def arm(expenses):
                return dict(
                    inputs=str(case),
                    budget=10,
                    attempts=expenses,
                    accepted=True,
                    regression=False,
                    guardrails=True,
                )

            result.append(
                dict(case=str(case), repeat=i, old=arm(old), new=arm(new), held_out=True, instrument=True)
            )
    result[-1]["new"]["regression"] = broken
    return result


class Economy(unittest.TestCase):
    def setUp(self):
        self.f = f = Factory()
        self.recorded_at = int(time.time()) - 60
        self.addCleanup(f.close)
        self.p = f("project.create", id="lab", policy={"themes": ["light", "dark"]})

    def intent(self, title, *, claim="Slot and checkout tests pass", evidence=None, **kw):
        return self.f(
            "ticket.submit",
            project="lab",
            title=title,
            scope=["app/**"],
            acceptance=[claim],
            verification={claim: evidence or ["product"]},
            authorized=True,
            **kw,
        )

    def run_change(self, title, patch, **kw):
        f = self.f
        evidence = {"path": "app/index.html", "contains": "<h1>Home comfort appointment</h1>"} if patch == "copy" else ["browser"]
        t = self.intent(title, claim=title, evidence=evidence, edits=[patch + ".patch"], **kw)
        t = f("run", ticket=t["id"])
        if t["state"] not in ("completed", "observing"):
            self.fail(f("check.show", candidate=t["candidate"]))
        return t

    def test_budgets(self):
        f = self.f
        t = self.intent("unknown model", mandatory=True, model="unavailable")
        self.assertEqual(f.fail("claim", ticket=t["id"]), "no_eligible_profile")
        t = self.intent("quota", budget={"quota": 0})
        self.assertEqual(f.fail("claim", ticket=t["id"]), "budget_exhausted")
        f("cost.policy", id="factory", mode="adaptive", reserve_disk=1 << 56)
        t = self.intent("competing resource")
        self.assertEqual(f.fail("claim", ticket=t["id"]), "storage_pressure")

    def test_cash_reservations(self):
        # No provider is launched. Reservation races exercise shared authority atomically.
        import concurrent.futures

        f = self.f
        f(
            "profile.put",
            id="limited",
            provider="claude",
            model="test",
            metered=True,
            authorized=True,
            enforced_cash=0.25,
            hard_cap_reference="reservation-only",
            credential="disabled",
            expires=int(time.time()) + 3600,
            image="python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
        )
        f("cost.policy", id="factory", limits={"cash": 0.25})
        f("cost.policy", id="lab", limits={"cash": 0.75})
        f("configure", expected=1, slots=2)
        # Reserve once, cancel with unknown billing, then verify the hold remains.
        a = self.intent("first", profile="limited", budget={"cash": 0.25})
        b = self.intent("second", profile="limited", budget={"cash": 0.25})
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda t: f.rpc(dict(op="claim", args={"ticket": t["id"]})), [a, b]))
        self.assertEqual(sum(x["ok"] for x in responses), 1)
        winner = next(x["result"] for x in responses if x["ok"])
        pending = b if a["id"] == winner["ticket"] else a
        f("ticket.cancel", ticket=winner["ticket"], expected=2, reason="remote charge unknown")
        self.assertEqual(f.fail("claim", ticket=pending["id"]), "no_eligible_profile")
        f("cost.usage", attempt=winner["id"], source="receipt", usage={"cash": 0})
        self.assertEqual(f("claim", ticket=pending["id"])["route"]["limits"]["cash"], 0.25)

    def test_accounting(self):
        f = self.f
        quote = f("quote", title="Expand trial", project="lab")
        self.assertEqual(quote["status"], "unpriced")
        self.assertFalse(f("status")["queue"])
        rates = {"patch": dict(input=2, output=10, read=1, date="2026-01-01", source="synthetic")}
        f(
            "cost.policy",
            id="factory",
            prices=rates,
            estimator=False,
            templates={"feature": {"input": 5000000, "output": 500000}},
        )
        t = self.intent("Price an end-to-end feature", kind="feature")
        self.assertEqual(t["forecast"]["api_equivalent"], 15)
        self.assertEqual(t["forecast"]["upper_usd"], 24)
        attempt = f("claim", ticket=t["id"])
        f("ticket.cancel", ticket=t["id"], expected=2, reason="termination test")
        self.assertTrue(f("cost.results", ticket=t["id"])["unknown"])

        def receipt(key, **usage):
            return f("cost.usage", attempt=attempt["id"], source=key, usage=usage)

        receipt("child", included_in="final", input=2000, output=1500)
        receipt("progress", sequence=1, input=100, output=20)
        usage = dict(sequence=2, input=7_000_000, output=550_000, cash=0, fee=0.5)
        receipt("final", **usage)
        receipt("final", **usage)
        res = f("cost.results", ticket=t["id"])
        self.assertEqual(res["measured_subtotal"], 19.5)
        self.assertEqual(res["variance"], 0.3)
        self.assertEqual(res["tallies"]["cash"], 0)
        self.assertEqual(res["tallies"]["fee"], 0.5)
        receipt("second", sequence=3, input=7_000_000, read=1_000_000, includes_read=True, output=550_000)
        self.assertEqual(f("cost.results", ticket=t["id"])["measured_subtotal"], 18.5)
        receipt("changed", model="unpriced", input=1000, output=100)
        self.assertIn(attempt["id"], f("cost.results", ticket=t["id"])["unknown"])

    def test_measurement_respects_whether_an_import_can_be_split(self):
        rows = [dict(sku=i % 7, quantity=i) for i in range(41)]
        snapshots = set()
        for name, split, counts in [("serial", False, [1]), ("parallel", True, [1, 2, 3])]:
            state = self.f("capacity.set", project="lab", id=name, floor=1, max=3, rate=8,
                           startup=1, cooldown=30, splittable=split)
            result = self.f("capacity.measure", id=name, rows=rows, demand=10**12, expected=state["rev"])
            self.assertEqual(result["action"], "admission_control")
            self.assertEqual(result["current"], 1)
            receipts = [self.f("record", kind="import", id=i) for i in result["measured"]["receipts"]]
            self.assertEqual([r["workers"] for r in receipts], [n for n in counts for _ in range(3)])
            self.assertTrue(all(r["cleaned"] and r["cash"] == 0 for r in receipts))
            snapshots.update(r["snapshot"] for r in receipts)
            self.assertEqual(self.f.fail("capacity.import", id=name, job="more", rows=rows), "import_deferred")
        self.assertEqual(len(snapshots), 1)

    def test_indivisible_import_keeps_the_reserved_floor_and_uses_one_worker(self):
        f = self.f
        state = f("capacity.set", project="lab", id="jobs", floor=2, max=4, rate=8,
                  startup=1, cooldown=30, splittable=False)
        rows = [dict(sku=i, quantity=2) for i in range(20)]
        first = f("capacity.import", id="jobs", job="order", rows=rows)
        self.assertEqual(first["workers"], 1)
        self.assertEqual(state["current"], 2)
        sample = f("capacity.sample", id="jobs", healthy=True, saturation=0.2, arrival=6)
        self.assertEqual(sample["comparison"]["current_per_second"], 8)
        self.assertEqual(sample["comparison"]["expanded_per_second"], 8)
        measured = f("capacity.measure", id="jobs", rows=rows, demand=1, expected=sample["rev"])
        self.assertEqual((measured["floor"], measured["current"]), (2, 2))
        rate = measured["measured"]["minimum_throughput"]
        self.assertEqual(measured["rate"], rate)
        busy = f("capacity.sample", id="jobs", healthy=True, saturation=0.2, arrival=rate * 1.25)
        self.assertEqual(busy["action"], "admission_control")
        report = busy["comparison"]
        self.assertEqual((report["current_per_second"], report["expanded_per_second"]), (rate, rate))
        self.assertEqual(report["extra_slots"], 0)
        self.assertGreater(report["admission_shortfall"], 0)
        self.assertEqual(f("capacity.import", id="jobs", job="order", rows=rows), first)

    def test_replayed_health_cannot_reopen_imports_after_a_stop(self):
        f = self.f
        rows = [dict(sku=1, quantity=3), dict(sku=1, quantity=2)]
        for name, stop, slots in [
            ("failure", dict(healthy=False), 1),
            ("busy", dict(healthy=True, saturation=1, arrival=2), 2),
        ]:
            with self.subTest(name=name):
                f("capacity.set", project="lab", id=name, floor=1, max=2, rate=8,
                  startup=1, cooldown=60, freshness=300)
                at = self.recorded_at
                report = dict(id=name, at=at, healthy=True, arrival=4, saturation=0.2)
                f("capacity.sample", **dict(report, at=at-1, arrival=10))
                first = f("capacity.import", id=name, job="first", rows=rows)
                self.assertEqual(first["workers"], 2)
                f("capacity.sample", **report)
                f("capacity.sample", id=name, at=at, **stop)
                blocked = f("capacity.sample", **report)
                self.assertEqual((blocked["action"], blocked["conflict_at"], blocked["current"]),
                                 ("freeze_missing_measurement", at, slots))
                self.assertEqual(f("capacity.sample", **report), blocked)
                self.assertEqual(f.fail("capacity.import", id=name, job="later", rows=rows), "import_deferred")
                self.assertEqual(f.fail("capacity.measure", id=name, rows=rows, demand=1,
                                        expected=blocked["rev"]), "import_deferred")
                self.assertEqual(f("capacity.import", id=name, job="first", rows=rows), first)
                fresh = f("capacity.sample", **dict(report, at=at+1))
                self.assertNotIn("conflict_at", fresh)
                later = f("capacity.import", id=name, job="later", rows=rows)
                self.assertEqual((later["workers"], later["snapshot"]), (slots, first["snapshot"]))

    def test_demand_needs_distinct_delayed_measurements(self):
        f = self.f
        f("capacity.set", id="pool", project="lab", floor=1, max=2, rate=8,
          startup=1, cooldown=1, freshness=300)
        report = dict(id="pool", at=self.recorded_at, healthy=True, saturation=0.1, arrival=0)
        first = f("capacity.sample", **report)
        self.assertEqual(first["low"], 1)
        self.assertEqual(f("capacity.sample", **report), first)
        for arrival in (1, 2):
            conflict = f("capacity.sample", **dict(report, arrival=arrival))
            self.assertEqual((conflict["action"], conflict["low"]), ("freeze_missing_measurement", 0))
            self.assertNotIn("comparison", conflict)
        later = f("capacity.sample", **dict(report, at=self.recorded_at+1))
        self.assertEqual((later["action"], later["low"]), ("hold", 1))
        self.assertNotIn("conflict_at", later)
        for i in range(2):
            direct = f("capacity.sample", id="pool", healthy=True, saturation=0.1, arrival=0)
            self.assertEqual(direct["low"], i+2)

    def test_capacity(self):
        f = self.f
        f("capacity.set", id="jobs", project="lab", floor=1, max=2, rate=8, startup=3, cooldown=60)
        self.assertEqual(f("capacity.sample", id="jobs")["current"], 1)
        self.assertEqual(
            f("capacity.sample", id="jobs", arrival=20, saturation=0.9, healthy=True)["action"],
            "admission_control",
        )
        self.assertEqual(
            f(
                "capacity.sample",
                id="jobs",
                arrival=2,
                saturation=0.5,
                healthy=True,
                remaining=200,
                deadline=int(time.time()) + 10,
            )["current"],
            2,
        )
        rows = [dict(sku=i % 17, quantity=100) for i in range(500)]
        batch = f("capacity.import", id="jobs", job="test", rows=rows)
        self.assertEqual(batch["workers"], 2)
        self.assertEqual(batch["distinct"], 17)
        self.assertTrue(batch["cleaned"])
        self.assertEqual(f("capacity.import", id="jobs", job="test", rows=rows), batch)
        self.assertEqual(
            f("capacity.sample", id="jobs", arrival=0, saturation=0.1, healthy=True)["action"], "cooldown"
        )
        for _ in range(4):
            self.assertEqual(f("capacity.sample", id="jobs", healthy=False)["current"], 1)
        healthy = f("capacity.sample", id="jobs", healthy=True, arrival=4, saturation=.4)
        self.assertEqual(healthy["action"],"cooldown")
        m = f("capacity.measure", id="jobs", expected=healthy["rev"], rows=rows, demand=1)
        self.assertEqual(m["measured"]["floor"],1)
        self.assertGreater(m["measured"]["slot_seconds"],0)
        for ref in m["measured"]["receipts"]:
            self.assertTrue(f("record",kind="import",id=ref)["cleaned"])
        self.assertEqual(f.fail("capacity.sample", id="jobs", at=1, healthy=True, arrival=999,
                                saturation=.5), "out_of_order_sample")

    def define(self, plans=None, window=0):
        return self.f(
            "objective.set",
            id="visits",
            project="lab",
            metric="completion",
            cohort="new",
            source="ledger",
            baseline=0.1,
            window=window,
            min_sample=2,
            denominator="capacity",
            guardrails={"complaint": 0},
            privacy="pseudonymous",
            stop="complaint",
            weighted=True,
            grant=dict(
                investigate=True,
                change=True,
                expose=True,
                adopt=True,
                plans=plans or [],
                trials=2,
                max_percent=50,
                scope=["app/**"],
                minimum=0.05,
                parameters={"threshold": [12, 24]},
                until=int(time.time()) + 3600,
                proactive=True,
            ),
        )

    def record(self, *items, trial=None):
        events = [
            dict(
                id=kind + str(who),
                kind=kind,
                subject=str(who),
                source="ledger",
                cohort="new",
                at=trial["started"] if trial else self.recorded_at + (0 if kind == "exposure" else 1),
                release=trial["release"] if trial else getattr(self, "observed_release", "v2"),
            )
            for kind, who in items
        ]
        return self.f("objective.record", id="visits", revision=1, events=events + events, **({"experiment":trial["id"]} if trial else {}))

    def test_calibration(self):
        import subprocess
        import tempfile
        from pathlib import Path

        f = self.f
        with tempfile.TemporaryDirectory() as tmp:

            def git(*args):
                return subprocess.check_output(
                    [
                        "git",
                        "-C",
                        tmp,
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "user.name=Trial",
                        "-c",
                        "user.email=a@localhost",
                        *args,
                    ],
                    text=True,
                )

            git("init", "-b", "main")
            (Path(tmp) / "series.txt").write_text("0\n")
            git("add", ".")
            git("commit", "-m", "base")
            f("project.adopt", id="series", repos={"work": tmp}, policy={"static_only": True})
            for i in range(8):
                patch = f"--- a/series.txt\n+++ b/series.txt\n@@ -1 +1 @@\n-{i}\n+{i + 1}\n"
                t = f(
                    "ticket.submit",
                    title=f"Change {i}",
                    project="series",
                    scope=["work/**"],
                    acceptance=["increment"],
                    verification={"increment": {"path": "work/series.txt", "equals": f"{i + 1}\n"}},
                    edits=[patch],
                    authorized=True,
                )
                t = f("run", ticket=t["id"])
                self.assertEqual(t["state"], "completed")
                f(
                    "cost.usage",
                    attempt=t["last_attempt"],
                    source="historical",
                    usage={"input": 100 + i * 2, "output": 10 + i},
                )
            rows = f("cost.list")["calibration"]
            self.assertTrue(rows[0]["adopt"])
            self.assertEqual(rows[0]["held_out"], 3)
            f(
                "cost.usage",
                attempt=t["last_attempt"],
                source="late",
                usage={"input": 1000000, "output": 15000},
            )
            self.assertFalse(f("cost.list")["calibration"][0]["adopt"])

    def test_attribution_window(self):
        self.define(window=60)
        now = int(time.time())
        events = [
            dict(id=kind + str(who), subject=str(who), kind=kind,
                 at=now-3600 if kind != "completion" else now-(3570 if who == 1 else 600),
                 cohort="new", release="other" if kind == "completion" and who == 1 else "prior", source="ledger")
            for who in [1,2] for kind in ["eligible","exposure","capacity","completion"]
        ]
        row = self.f("objective.record", id="visits", revision=1, events=events*2)
        self.assertEqual(row["events"], 8)
        self.assertEqual(row["estimate"], 0)
        self.f("learning.scan")
        e = self.f("list", kind="experiment")[0]
        e = self.f("experiment.evaluate", id=e["id"], pairs=pairs())
        self.assertEqual(self.f.fail("experiment.expose", id=e["id"], expected=e["rev"], percent=5, cohort="new"),
                         "exposure_denied")
        sparse = []
        for i, pair in enumerate(pairs()):
            pair["old"]["inputs"] = pair["new"]["inputs"] = pair["case"] = str(i)
            sparse.append(pair)
        result = self.f("learning.compare", kind="route", ticket=e["ticket"], candidate="offline", pairs=sparse)
        self.assertEqual(result["verdict"], "inconclusive")
        self.assertFalse(self.f("list", kind="choice"))

    def test_storage_receipt_and_frozen_scope(self):
        f = self.f
        tiny = self.intent("tiny", budget={"storage": 1}, edits=["copy.patch"])
        self.assertEqual(f.fail("claim",ticket=tiny["id"]), "storage_budget")
        self.assertFalse(f("workspace.list", ticket=tiny["id"]))
        f("cost.policy",id="factory",estimator=False,prices={"patch":dict(input=2, output=10, date="2026-01-01",source="synthetic")})
        parent = self.intent("parent", kind="feature")
        child = self.intent("child", parent=parent["id"], edits=["copy.patch"])
        criteria = {"Appointment heading": {"path": "app/index.html", "contains": "<h1>Home comfort appointment</h1>"},
                    "Slot available": ["product"], "Checkout total": ["browser"]}
        f("ticket.revise", ticket=child["id"], expected=1, changes=dict(acceptance=list(criteria), verification=criteria))
        self.assertAlmostEqual(f("cost.results",ticket=parent["id"],family=True)["remaining_usd"],.075)
        changed = f("run",ticket=child["id"],until="commit")
        f("ticket.cancel",ticket=child["id"],expected=changed["rev"],reason="delayed billing")
        a = changed["attempt"]
        f("cost.usage",attempt=a,source="x",usage=dict(input=25000,output=1000))
        f("cost.usage",attempt=a,source="y",usage=dict(input=20000,output=1000,replaces="x"))
        self.assertEqual(f.fail("cost.usage",attempt=a,source="z",usage=dict(input=19000,output=1000,replaces="x")), "superseded_receipt")
        res = f("cost.results",ticket=child["id"])
        self.assertGreater(res["committed"]["storage"],1)
        self.assertAlmostEqual(res["variance"],-1/3)
        self.assertAlmostEqual(res["intake_variance"],1/9)
        inferred = f("cost.usage",attempt=a,source="modelled",usage=dict(inferred=True,read=15000))
        self.assertEqual(inferred["category_coverage"]["read"],"inferred")
        self.assertEqual(inferred["coverage"],"partial")
        self.assertAlmostEqual(inferred["equivalent"],.05)

    def test_route_acceptance(self):
        f = self.f
        for name,prob,seconds in [("fragile",.01,1),("reliable",1,2)]:
            f("profile.put",id=name,provider="external",image="python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
              argv=["python3","-V"], acceptance=prob,expected_seconds=seconds,expires=int(time.time())+300,authorized=True,projects=["lab"])
        t = self.intent("choose",risk="high",profiles=["fragile","reliable"])
        self.assertEqual(f("claim",ticket=t["id"])["route"]["profile"],"reliable")
        f("ticket.cancel",ticket=t["id"],expected=2,reason="reservation only")

    def test_j6_trials(self):
        f = self.f
        self.addCleanup(f, "release.stop", project="lab")
        self.test_calibration()
        prior = self.run_change("Initial schedule", "copy")
        solver = "def route(work, threshold=24):\n    return sorted(range(len(work)), key=lambda i:work[i][0]) if threshold >= 24 else list(range(len(work)))"
        patch = "--- /dev/null\n+++ b/routes.py\n@@ -0,0 +1,2 @@\n+" + solver.replace("\n", "\n+") + "\n"
        self.define([dict(parameter="threshold", value=24, edits=[patch])])
        self.assertEqual(
            f.fail("experiment.start", id="visits", revision=1, parameter="promise", value=10),
            "protected_commitment",
        )
        self.assertEqual(f("learning.scan")["experiments"], 2)
        x, y = f("list", kind="experiment")
        draft = f("status", ticket=x["ticket"])
        self.assertEqual(f.fail("ticket.revise", ticket=draft["id"], expected=draft["rev"],
                                changes={"edits": []}), "protected")
        f("ticket.revise", ticket=draft["id"], expected=draft["rev"], changes={"authorized": True})
        self.assertIn("protected_evaluation", f("explain", ticket=draft["id"])["reasons"])
        self.assertEqual(f.fail("claim", ticket=draft["id"]), "ineligible")
        self.assertEqual(
            f("experiment.evaluate", id=x["id"], pairs=pairs(broken=True))["state"], "regression"
        )
        trial = f("experiment.evaluate", id=y["id"], pairs=pairs())
        self.assertAlmostEqual(trial["result"]["totals"][1], 18)
        self.assertAlmostEqual(trial["result"]["totals"][0], 22)
        self.assertEqual(f.fail("experiment.expose", id=trial["id"], expected=trial["rev"], percent=5, cohort="new"), "exposure_denied")
        helper = ProtectedTrials()
        helper.f = f
        helper.expiry = int(time.time()) + 1200
        helper.profile("dispatch", solver + "\nprint(json.dumps(route(work, spec['parameters'].get('threshold',0))))")
        cases = [{"input": [[n,0],[180+n,0],[2*n,0],[181+n,0]]} for n in (1,2,3,4)]
        f("learning.register", id="routing", kind="experiment", experiment=trial["id"],
          baseline="dispatch", candidate="dispatch", metric="distance", until=helper.expiry, cases=cases)
        self.assertEqual(f("learning.scan")["evaluation"]["result"]["verdict"], "accepted")
        change = f("run", ticket=trial["ticket"])
        self.assertEqual(change["state"], "observing", change)
        r = f("release.observe", release=change["release"], event="cohort", samples=200, errors=0, p95=50, duplicates=0, healthy=True)
        self.assertEqual(r["exposure"], 5)
        trial = f("record", kind="experiment", id=trial["id"])
        self.assertEqual(f.fail("experiment.expose", id=trial["id"], expected=trial["rev"], percent=25, cohort="new"), "adoption_denied")
        row = self.record(("click", 1), ("eligible", 1), ("eligible", 2), ("completion", 1), trial=trial)
        self.assertIsNone(row["estimate"])
        self.assertEqual(row["state"], "insufficient")
        row = self.record(("exposure", 1), ("exposure", 2), ("capacity", 1), ("capacity", 2), trial=trial)
        self.assertEqual(row["estimate"], 0.5)
        trial = f("experiment.expose", id=trial["id"], expected=trial["rev"], percent=25, cohort="new")
        self.assertEqual(trial["state"], "adopted")
        self.assertEqual(f("record", kind="release", id=trial["release"])["exposure"], 25)
        row = self.record(("refund", 1), ("complaint", 2), trial=trial)
        self.assertEqual(f("record", kind="deployment", id="lab")["active"], prior["release"])
        f("project.create", id="trial")
        helper.test_removal()
        self.assertTrue(f("record",kind="lesson",id="style")["active"])
        self.assertEqual(row["estimate"], 0)
        self.assertEqual(f("record", kind="experiment", id=trial["id"])["state"], "withdrawn")
        t = self.intent("retest defaults", edits=["red.patch"])
        f(
            "learning.add",
            id="retry",
            ticket=t["id"],
            instruction="Manually retry every request",
            case="after ack loss",
            profile="offline",
            due=1,
        )
        self.assertEqual(
            f("learning.compare", kind="guidance", lesson="retry", ticket=t["id"], pairs=pairs())["verdict"],
            "unobserved",
        )
        f("learning.scan")
        launched = f("run", ticket=t["id"], until="commit")
        f("ticket.cancel", ticket=t["id"], expected=launched["rev"], reason="check usage")
        for broken in (False, True):
            f("learning.compare", kind="guidance", lesson="retry", ticket=t["id"], pairs=pairs(broken=broken))
            self.assertTrue(f("record", kind="lesson", id="retry")["active"])
        f("learning.compare", kind="route", ticket=t["id"], candidate="offline", pairs=pairs())
        drift = pairs()
        drift[0]["instrument"] = False
        self.assertEqual(
            f("learning.drift", ticket=t["id"], profile="offline", tool="1", pairs=drift)["verdict"],
            "unavailable",
        )
        f("learning.drift", ticket=t["id"], profile="offline", tool="1", pairs=pairs(broken=True))
        follow = self.intent("frozen route")
        self.assertEqual(f.fail("claim", ticket=follow["id"]), "no_eligible_profile")
        f("learning.drift", ticket=t["id"], profile="offline", tool="2", pairs=pairs())
        self.assertEqual(f.fail("claim", ticket=follow["id"]), "no_eligible_profile")
        destination = Factory()
        self.addCleanup(destination.close)
        destination("project.create", id="upstream")
        self.assertEqual(f.fail("learning.propose", topic="timeout"), "sharing_denied")
        f("learning.sharing", enabled=True)
        self.assertEqual(f.fail("learning.propose", topic="timeout", private="sensitive"), "sharing_denied")
        proposal = f("learning.propose", topic="timeout")
        destination("learning.trust", **f("learning.identity"))
        one = destination("learning.receive", project="upstream", proposal=proposal)
        self.assertEqual(one, destination("learning.receive", project="upstream", proposal=proposal))
        self.assertEqual(one["state"], "untrusted")
        # Keep the original installation for both the outbound contribution
        # and the inbound qualification after opting out of further sharing.
        f("learning.sharing", enabled=False, expected=1)
        self.assertEqual(f.fail("learning.propose",topic="routing"),"sharing_denied")
        destination("project.create", id="trial")
        helper.f = destination
        helper.cases = cases
        self.addCleanup(helper.doCleanups)
        helper.test_distribution(local=f)

    def test_j2_followup(self):
        f = self.f
        self.addCleanup(f, "release.stop", project="lab")
        red = "rgb(179, 38, 30)"
        header = dict(selector="header", property="display", light="flex", dark="flex")
        first = self.intent("Red sign-in button in both themes", edits=["copy.patch"], design=[header])
        # Reproduce a historical gap. The browser ran, but its design assertions missed the colors.
        colors = [f"Rendered {theme} sign-in background-color {red}" for theme in ("light", "dark")]
        f("ticket.revise", ticket=first["id"], expected=1, changes=dict(
            acceptance=colors, verification={color: ["browser"] for color in colors}))
        first = f("run", ticket=first["id"])
        unsupported = f("learning.report", project="lab", first=first["release"], surface="login",
                        theme="dark", expected="rgb(1, 2, 3)")
        self.assertEqual(unsupported["state"], "unconfirmed_commitment")
        self.assertFalse(f("list",kind="correction"))
        report = dict(project="lab", theme="dark", expected=red, first=first["release"])
        issue = f("learning.report", surface="login", **report)
        self.assertEqual(issue["state"], "incomplete")
        correction = f("record", kind="correction", id=issue["original"]["ticket"])
        self.assertEqual(correction["declared"], [header])
        self.assertEqual(correction["detection"]["kind"], "missing_assertion")
        self.assertFalse(f("record", kind="ticket", id=issue["ticket"])["authorized"])
        self.assertEqual(issue, f("learning.report", surface="sign-in", **report))
        self.assertEqual(f("learning.report", surface="admin", **report)["state"], "unlinked")

        def design(color):
            return [dict(selector="button.sign-in", property="background-color", light=color, dark=color)]

        corrected = self.run_change("Repair dark override", "red", design=design(red))
        self.assertEqual(
            f("learning.report", surface="login", current=corrected["release"], **report)["state"],
            "corrected",
        )
        orange = "rgb(161, 61, 0)"
        proposal = f(
            "learning.report",
            project="lab",
            theme="light",
            surface="login",
            intent="preference",
            expected=orange,
        )
        self.assertFalse(proposal["clarification"])
        self.assertEqual(proposal["themes"], ["light", "dark"])
        changed = self.run_change("Change login button to orange", "red-to-orange", design=design(orange))
        self.assertEqual(changed["state"], "completed")
        self.assertEqual(f("learning.status", project="lab")["corrections"], 1)

        project = f("record", kind="project", id="lab")
        surfaces = {"navigation": dict(path="app/index.html", selector="header", property="display",
                                       aliases=["masthead"], audience="staff")}
        f("project.policy", project="lab", expected=project["rev"], policy=dict(project["policy"], surfaces=surfaces))
        observation = dict(project="lab", surface="masthead", theme="dark", expected="flex",
                           first=first["release"], current=changed["release"])
        self.assertEqual(f.fail("learning.report", **observation), "wrong_audience")
        view = f("learning.report", **observation, audience="staff")
        self.assertEqual(view["state"], "not_reproduced")
        self.assertEqual(view["current"]["render"]["dark"]["value"], "flex")
        self.assertEqual(view["surface"], "navigation")

    def test_j4_replay(self):
        f = self.f
        self.addCleanup(f, "release.stop", project="lab")
        first = self.run_change("Appointment wording", "copy")
        release = f("record", kind="release", id=first["release"])
        sha = release["manifest"]["pins"]["app"]
        storm = [
            dict(
                id="cart-" + str(i),
                payload=dict(
                    subject="checkout-stock",
                    service="checkout",
                    release=first["release"],
                    state="regression",
                    trace="trace-" + str(i),
                    metric="stock-queries",
                    value=40,
                ),
            )
            for i in range(800)
        ]
        signals = f("signals.batch", project="lab", events=storm + storm[:20])
        self.assertEqual(len({s["ticket"] for s in signals}), 1)
        self.assertEqual(f("record", kind="episode", id=signals[0]["episode"])["count"], 800)
        t = self.intent(
            "Batch stock lookups",
            claim="Batch stock lookups", evidence=["checkout"],
            edits=["checkout.patch"],
            scenario="checkout",
            canary=True,
            parent=signals[0]["ticket"],
        )
        event = dict(
            ticket=t["id"],
            release=first["release"],
            revision=sha,
            count=800,
            size=40,
            queries=40,
            address="unsafe",
        )
        incident = f("diagnostic.capture", **event)
        self.assertNotIn("address", incident)
        self.assertEqual(f("diagnostic.capture", **event), incident)
        t = f("run", ticket=t["id"], until="commit")
        candidate = f("record", kind="candidate", id=t["candidate"])
        arguments = dict(diagnostic=incident["id"], base=sha, candidate=candidate["pins"]["app"])
        self.assertEqual(f.fail("check.run", candidate=t["candidate"]), "reproduction_required")
        result = f("reproduce", **arguments)
        self.assertEqual(result["state"], "verified_locally", result)
        replay = f("reproduce", bundle=result["id"])
        self.assertEqual(replay["state"], "verified_locally")
        # A second authority gets just the approved portable file and its independently retained digest.
        from pathlib import Path
        import hashlib
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            independent = Factory(Path(directory) / "independent")
            package = Path(directory) / "checkout.json"
            exported = f("diagnostic.export", bundle=replay["id"], output=str(package))
            args = dict(file=str(package), sha256=exported["sha256"])
            self.assertEqual(independent.fail("diagnostic.replay", **dict(args, sha256="0"*64)), "bundle_mismatch")
            document = json.loads(package.read_bytes())
            raw = package.read_bytes()
            del document["objects"][replay["spec"]["probe"]]
            changed = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
            package.write_bytes(changed)
            self.assertEqual(independent.fail("diagnostic.replay", file=str(package),
                             sha256=hashlib.sha256(changed).hexdigest()), "incomplete_bundle")
            package.write_bytes(raw)
            verified = independent("diagnostic.replay", **args)
            self.assertEqual(verified["state"], "verified_locally")
            self.assertEqual(verified["origin"]["bundle"], replay["id"])
            self.assertNotEqual(verified["evidence"], replay["evidence"])
            self.assertFalse(independent("list", kind="comparison"))
            self.assertFalse(independent("list", kind="project"))
        slot = f("record", kind="attempt", id=t["attempt"])
        t = f("run", ticket=t["id"], **{"continue": slot["fence"]})
        self.assertEqual(t["state"], "observing", t)
        self.assertEqual(
            f("release.observe", release=t["release"], event="unknown", samples=0)["state"], "paused"
        )
        self.assertEqual(f("diagnostic.followup", bundle=replay["id"])["exposure"], "pending")
        generic = dict(release=t["release"], samples=150, errors=0, p95=80, duplicates=0, healthy=True)
        self.assertEqual(f("release.observe", **generic, event="unattributed")["state"], "paused")
        cohort = dict(release=t["release"], cohort=5, at=int(time.time()), eligible=120, queries=120,
                      completed=119, declines=1, reservation_errors=0, baseline_p95=150, minimum_size=40)
        self.assertEqual(f.fail("release.observe", **generic, event="other", checkout=dict(cohort, cohort=100)),
                         "invalid_telemetry")
        self.assertEqual(f("release.observe", **generic, event="measured", checkout=cohort)["state"], "active")
        self.assertEqual(f("diagnostic.followup", bundle=replay["id"])["exposure"], "confirmed")
        self.assertEqual(
            f(
                "release.observe",
                release=t["release"],
                event="slow",
                samples=120,
                errors=8,
                p95=200,
                duplicates=0,
                healthy=True,
            )["state"],
            "withdrawn",
        )
        self.assertEqual(f("record", kind="deployment", id="lab")["active"], first["release"])
        self.assertEqual(f("diagnostic.followup", bundle=replay["id"])["exposure"], "regression")
        self.observed_release = first["release"]
        self.define()
        self.assertEqual(self.record(("eligible", 1), ("click", 1))["state"], "insufficient")
        healthy = f(
            "release.observe",
            release=first["release"],
            event="healthy",
            samples=240,
            errors=0,
            p95=85,
            duplicates=0,
            healthy=True,
        )
        self.assertEqual(healthy["state"], "active")
        self.assertEqual(
            self.record(("capacity", 1), ("exposure", 1), ("complaint", 1))["state"], "guardrail"
        )


class ProtectedTrials(unittest.TestCase):
    """The grader alone knows correctness and computes the cost of a route."""

    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.f("project.create", id="trial")
        self.expiry = int(time.time()) + 1200
        self.cases = [{"input": [[n, 0], [100 + n, 0], [2 * n, 0], [101 + n, 0]]} for n in (1, 2, 3, 4)]

    def profile(self, name, code):
        self.f(
            "profile.put",
            id=name,
            provider="external",
            model="python",
            authorized=True,
            expires=self.expiry,
            image="python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016",
            argv=["python3", "-c", "import json,sys; spec=json.load(sys.stdin); work=spec['work']\n" + code],
        )

    def test_held_out(self):
        f = self.f
        code = """ids=list(range(len(work)))
if spec['parameters'].get('lookahead',0):
    ids.sort(key=lambda i:work[i][0])
print(json.dumps(ids))"""
        self.profile("dispatch", code)
        self.profile("drops", "print(json.dumps(list(range(len(work)-1))))")
        self.profile("sorted", "print(json.dumps(sorted(range(len(work)),key=lambda i:work[i][0])))")
        f(
            "objective.set",
            id="miles",
            project="trial",
            metric="completion",
            cohort="new",
            source="backend",
            baseline=0.1,
            window=0,
            min_sample=2,
            denominator="capacity",
            guardrails={"miss": 0},
            privacy="synthetic",
            stop="miss",
            grant=dict(
                investigate=True,
                change=True,
                trials=1,
                scope=["app/**"],
                minimum=0.05,
                parameters={"lookahead": [0, 1]},
                until=self.expiry,
            ),
        )
        exp = f("experiment.start", id="miles", revision=1, parameter="lookahead", value=1)
        suite = dict(
            id="dispatch",
            experiment=exp["id"],
            kind="experiment",
            baseline="dispatch",
            candidate="dispatch",
            until=self.expiry,
            cases=self.cases,
            metric="distance",
        )
        f("learning.register", **suite)
        self.assertEqual(f.fail("learning.run", id="dispatch", pairs=[]), "protected_evaluation")
        job = f("learning.scan")["evaluation"]
        self.assertEqual(job["result"]["verdict"], "accepted", job)
        self.assertEqual(job["pairs"], 8)
        self.assertEqual(f("record", kind="experiment", id=exp["id"])["state"], "accepted")
        self.assertEqual(f.fail("learning.run", id="dispatch"), "closed")
        # The claim reserves a future tour artifact. The paired trials separately score each returned route.
        t = f(
            "ticket.submit",
            project="trial",
            title="Order the stops",
            profiles=["dispatch", "sorted"],
            scope=["app/**"],
            acceptance=["all stops"],
            verification={"all stops": {"path": "app/tour.json", "equals": "[0, 2, 1, 3]"}},
            authorized=True,
        )
        for contender, verdict in (("drops", "regression"), ("sorted", "accepted")):
            f(
                "learning.register",
                id=contender,
                kind="route",
                ticket=t["id"],
                baseline="dispatch",
                candidate=contender,
                until=self.expiry,
                cases=self.cases,
                metric="distance",
            )
            job = f("learning.run", id=contender)
            self.assertEqual(job["result"]["verdict"], verdict, job)
        self.assertEqual(f("claim", ticket=t["id"])["route"]["profile"], "sorted")

    def test_matched_costs(self):
        # Unit challenge of the released estimator, not fabricated controller records.
        from helper import BIN
        from pathlib import Path
        import sys
        root = Path(BIN).resolve().parent.parent
        if not (root / "engine").exists():
            root = root.parent
        sys.path.insert(0, str(root / "engine"))
        try:
            from economy_routes import episodes, compare
        finally:
            sys.path.pop(0)

        tickets, attempts = {}, []
        # A gets mostly easy work. B inherits the hard cases. Matching should
        # reverse the naive ranking even though A's first calls look cheaper.
        for profile, counts in (("A", (8,2)), ("B", (2,8))):
            for hard, n in enumerate(counts):
                for i in range(n):
                    tid = profile+str(hard)+str(i)
                    tickets[tid] = dict(state="completed")
                    def charge(worker, cost, rev):
                        attempts.append(dict(ticket=tid, ticket_revision=rev, at=1, profile=worker,
                            comparable=str(hard), stratum=str(hard), profile_revision=1,
                            debit=dict(seconds=1,cash=0,quota=1), coverage="reported", equivalent=cost))
                    if profile == "A":
                        charge("A", 1, 1)
                        charge("B", 10 if hard else 1, 3)
                    else:
                        charge("B", 10 if hard else 1, 1)
        def results(incidents=()):
            return compare(list(episodes(reversed(attempts),tickets,set(),set(incidents))),"B","A")
        matched = results()
        a,b = matched["arms"]["A"], matched["arms"]["B"]
        self.assertLess(a["measured_total"],b["measured_total"])
        self.assertEqual(a["inherited"],10)
        self.assertEqual((a["cost_per_acceptance"],b["cost_per_acceptance"]),(6.5,5.5))
        self.assertEqual(matched["status"],"cost_regression")
        self.assertEqual(results(["A00"])["arms"]["A"]["corrected"],1)
        attempts[0]["coverage"]="unknown"
        self.assertEqual(results()["status"],"uncertain")
        self.assertIsNone(results()["arms"]["A"]["cost_per_acceptance"])

    def test_delayed_correction(self):
        f = self.f
        self.addCleanup(f, "release.stop", project="trial")
        self.profile("baseline", "print(json.dumps(list(range(len(work)))))")
        self.profile("faster", """if isinstance(work,dict):
    from pathlib import Path
    target = Path('app/index.html')
    target.write_text(target.read_text().replace('Home comfort visit', 'Home comfort appointment'))
    print(json.dumps(dict(outcome='edited', model='python')))
else:
    print(json.dumps(sorted(range(len(work)),key=lambda i:work[i][0])))""")
        f("cost.policy", id="trial", prices={"python":dict(input=2,output=10,date="2026-01-01",source="synthetic")})
        def task(title):
            # Exercise a delayed correction when the browser suite missed the stated dark-mode requirement.
            claim = "Rendered dark sign-in background-color rgb(179, 38, 30)"
            return f("ticket.submit", project="trial", title=title, scope=["app/**"],
                     acceptance=[claim], verification={claim: ["browser"]},
                     profiles=["baseline", "faster"], authorized=True)
        t = task("Change heading and fix sign-in")
        f("learning.register", id="paired", kind="route", baseline="baseline", candidate="faster",
          metric="distance", cases=self.cases, until=self.expiry, ticket=t["id"])
        self.assertEqual(f("learning.scan")["evaluation"]["result"]["verdict"], "accepted")
        pilot = f("run", ticket=t["id"])
        self.assertEqual(pilot["state"], "completed", pilot)
        self.assertEqual(pilot["route"]["profile"], "faster")
        f("learning.scan")
        self.assertEqual(f("list",kind="choice")[0]["stage"], "observing")
        r = f("cost.routes", project="trial", baseline="baseline", candidate="faster", ticket=t["id"])
        self.assertEqual(r["status"], "no_overlap")
        self.assertEqual(r["arms"]["faster"]["unknown"],1)
        f("cost.usage", attempt=pilot["last_attempt"], source="meter", usage=dict(input=250,output=50))
        f("learning.scan")
        self.assertEqual(f("list",kind="choice")[0]["stage"], "adopted")
        finding=f("learning.report", project="trial", surface="login", theme="dark",
                  first=pilot["release"], expected="rgb(179, 38, 30)")
        self.assertEqual(finding["state"], "incomplete")
        retry = task("Fix the missed dark override")
        self.assertEqual(f("claim",ticket=retry["id"])["route"]["profile"], "baseline")
        choice=f("list",kind="choice")[0]
        self.assertEqual((choice["stage"],choice["reason"]),("reverted","delayed_defect"))
        f("ticket.cancel",ticket=retry["id"],expected=2,reason="reservation only")
        r=f("cost.routes", project="trial", baseline="baseline", candidate="faster", ticket=t["id"])
        self.assertEqual(r["arms"]["faster"]["corrected"], 1)
        self.assertEqual(r["arms"]["faster"]["accepted"], 0)
        self.assertIsNone(r["arms"]["faster"]["cost_per_acceptance"])

    def test_removal(self):
        f = self.f
        self.profile(
            "local",
            """if isinstance(work,dict):
    from pathlib import Path
    import hashlib
    used = [hashlib.sha256(x.encode()).hexdigest() for x in spec["guidance"] if "final term" in x]
    Path('app/summary.txt').write_text(work['title'] + (" include tail" if used else ""))
    print(json.dumps(dict(outcome='edited',guidance_used=used)))
else:
    # Migrated tasks include the final term by default. A legacy partition still needs the instruction.
    include = work[0] >= 0 or any("final term" in x for x in spec["guidance"])
    print(json.dumps(sum(work if include else work[:-1])))""",
        )
        t = f(
            "ticket.submit",
            project="trial",
            title="Write summary",
            profile="local",
            scope=["app/**"],
            acceptance=["save title"],
            verification={"save title": {"path": "app/summary.txt", "contains": "Write summary"}},
            authorized=True,
        )
        f(
            "learning.add",
            id="style",
            profile="local",
            ticket=t["id"],
            case="retained total",
            instruction="Review the numbers and remember to include the final term.",
            due=1,
        )
        f("learning.add", id="ignored", profile="local", ticket=t["id"], case="doc",
          instruction="Use numbered sections", due=self.expiry)
        t = f("run", ticket=t["id"], until="commit")
        f("ticket.cancel", ticket=t["id"], expected=t["rev"], reason="retained guidance example")
        ignored = f("record", kind="lesson", id="ignored")
        self.assertEqual((ignored["deliveries"], ignored["uses"]), (1, 0))
        self.assertEqual(f("record", kind="lesson", id="style")["uses"], 1)
        self.assertEqual(f("learning.compare", ticket=t["id"], kind="guidance", lesson="ignored",
                           pairs=pairs())["verdict"], "unobserved")
        f(
            "learning.register",
            id="trim",
            kind="guidance",
            lesson="style",
            baseline="local",
            candidate="local",
            metric="context",
            until=self.expiry,
            cases=[{"input": [i, -1, 20], "expected": i + 19} for i in range(4)],
            followups=[[{"input":[-i, 5, 3], "expected":8-i} for i in range(1,5)]],
            runs=1, recurring=True, review_after=1,
        )
        result = f("learning.scan")["evaluation"]
        self.assertEqual(result["result"]["verdict"], "accepted", result)
        self.assertFalse(f("record", kind="lesson", id="style")["active"])
        self.assertEqual(f("record",kind="suite",id="trim")["remaining"], 0)
        self.assertIsNone(f("learning.scan")["evaluation"])
        t = f("ticket.submit", project="trial", title="Legacy request", profile="local",
              scope=["app/**"], acceptance=["save title"], authorized=True,
              verification={"save title": {"path": "app/summary.txt", "contains": "Legacy request"}})
        t = f("run", ticket=t["id"], until="commit")
        f("ticket.cancel", ticket=t["id"], expected=t["rev"], reason="new task mix")
        next_review = f("learning.scan")["evaluation"]
        self.assertEqual(next_review["pairs"], 16, next_review)
        self.assertEqual(next_review["result"]["verdict"], "regression")
        lesson = f("record", kind="lesson", id="style")
        self.assertEqual((lesson["active"],lesson["decision"],lesson["uses"]),(True,"restore",1))
        self.assertEqual(lesson["contrary"]["evaluation"],next_review["id"])
        self.assertEqual(f("record",kind="suite",id="trim")["cycle"],1)
        self.assertGreater(lesson["review_seconds"],0)

    def test_distribution(self, local=None):
        from copy import deepcopy

        upstream = self.f
        origin = Factory()
        self.addCleanup(origin.close)
        if local is None:
            local = Factory()
            self.addCleanup(local.close)
        local("project.create", id="downstream")
        for factory in [upstream, local]:
            self.f = factory
            self.profile("simple", "print(json.dumps(list(range(len(work)))))")
            self.profile("sorted", "print(json.dumps(sorted(range(len(work)),key=lambda i:work[i][0])))")
        origin("learning.sharing", enabled=True)
        proposal = origin("learning.propose", topic="routing")
        upstream("learning.trust", **origin("learning.identity"))
        item = upstream("learning.receive", project="trial", proposal=proposal)
        upstream("learning.sharing", enabled=True)
        self.assertEqual(upstream.fail("learning.export", proposal=item["id"], expected=1), "approval_required")
        upstream("learning.register", id="independent", kind="route", ticket=item["ticket"], baseline="simple",
                 candidate="sorted", until=self.expiry, metric="distance", cases=self.cases)
        job = upstream("learning.run", id="independent")
        approved = upstream("learning.approve", proposal=item["id"], evaluation=job["id"], expected=1)
        envelope = upstream("learning.export", proposal=item["id"], expected=approved["rev"])
        self.assertNotIn(item["ticket"], str(envelope))
        self.assertNotIn("sorted", str(envelope))
        def task(title):
            return local("ticket.submit", project="downstream", scope=["app/**"], profiles=["simple","sorted"],
                         title=title, acceptance=["visit all stops"], authorized=True,
                         verification={"visit all stops": {"path": "app/tour.json", "equals": "[0, 2, 1, 3]"}})
        t = task("Choose a tour")
        cases = [{"input":[[n,1],[180+n,1],[2*n,1],[181+n,1]]} for n in (5,6,7,8)]
        args = dict(ticket=t["id"], baseline="simple", candidate="sorted", cases=cases)
        self.assertEqual(local.fail("learning.qualify", envelope=envelope, **args), "untrusted_publisher")
        identity = upstream("learning.publisher")
        local("learning.pin", enabled=True, expected=0, **identity)
        bad=deepcopy(envelope)
        bad["data"]["candidate"]="0"*64
        self.assertEqual(local.fail("learning.qualify", envelope=bad, **args), "bad_signature")
        self.assertEqual(local("list", kind="choice"), [])
        other = local("ticket.submit", project="downstream", scope=["maps/**"], profiles=["simple","sorted"],
                      title="Already ordered", acceptance=["visit all stops"], authorized=True)
        equivalent = [{"input": [[n,0],[2*n,0],[3*n,0],[4*n,0]]} for n in (5,6,7,8)]
        rejected = local("learning.qualify", envelope=envelope,
                         **dict(args,ticket=other["id"],cases=equivalent))
        self.assertEqual(rejected["state"], "inconclusive")
        self.assertEqual(local("list", kind="choice"), [])
        self.assertEqual(local.fail("learning.qualify", envelope=envelope, retry_suite=rejected["suite"],
                                    **args), "stale_retry")
        adoption=local("learning.qualify",envelope=envelope,**args)
        self.assertEqual(adoption["state"], "accepted", adoption)
        self.assertEqual(local("learning.qualify",envelope=envelope,**args), adoption)
        self.assertEqual(local.fail("learning.qualify", envelope=envelope, retry_suite=adoption["suite"],
                                    **args), "stale_retry")
        self.assertEqual(local("claim",ticket=t["id"])["route"]["profile"], "sorted")
        local("ticket.cancel",ticket=t["id"],expected=2,reason="rehearse revocation")
        local("learning.pin",enabled=False,expected=1,**identity)
        final = task("After revocation")
        self.assertEqual(local("claim",ticket=final["id"])["route"]["profile"], "simple")
        local("ticket.cancel", ticket=final["id"], expected=2, reason="end qualification")
