"""Cross-check local estimates, protected trials and delayed evidence through public RPCs."""

import concurrent.futures
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from helper import Factory
import test_control
from test_runtime import IMAGE


class AccountingBoundaries(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.f("project.create", id="local")

    def profile(self, name, code, **extra):
        return self.f("profile.put", id=name, provider="external", image=IMAGE, authorized=True,
                      argv=["python3", "-ISc", code], expires=int(time.time()) + 1800, **extra)

    def test_parallel_family_and_repricing(self):
        f = self.f
        with tempfile.TemporaryDirectory() as root:
            repos = {name: str(Path(root) / name) for name in ("api", "web")}
            for repo in repos.values():
                test_control.repo(Path(repo), {"a": "a", "b": "b"})
            f("project.adopt", id="split", repos=repos, policy={"static_only": True})
            self.assertEqual(f("quote", project="split", title="measure")["status"], "unpriced")
            self.assertFalse(f("list", kind="ticket"))
            f("setup", slots=2)

            def rate(value, rev):
                prices = {name: dict(input=value, output=10, read=1, write=3, date="2026-12-14",
                                     source="exercise") for name in ("patch", "second")}
                f("cost.policy", id="split", prices=prices, estimator=False, expected=rev)

            def ticket(title, path, **args):
                source = "api/a" if path == "**" else path
                return f("ticket.submit", project="split", title=title, authorized=True,
                         scope=[path], acceptance=["Local data preserved"],
                         verification={"Local data preserved": {"path": source, "equals": Path(source).name}}, **args)

            rate(2, 0)
            parent = ticket("shared setup", "**", kind="feature")
            tasks = [ticket(name, name, parent=parent["id"], budget=dict(seconds=30, storage=1 << 20))
                     for name in ("api/a", "api/b", "web/a")]
            summary = f("cost.results", ticket=parent["id"], family=True)
            self.assertAlmostEqual(summary["remaining_usd"], .105)  # 3 x .045 less one shared .030
            self.assertAlmostEqual(summary["high_scenario_usd"], .168)
            self.assertEqual(sum(x["setup_already_allocated"] > 0 for x in summary["allocations"]), 1)
            rate(6, 1)
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                a, b = pool.map(lambda t: f("claim", ticket=t["id"]), tasks[::2])
            rate(90, 2)
            criteria = {"API data preserved": {"path": "api/a", "equals": "a"},
                        "Web data preserved": {"path": "web/a", "equals": "a"}}
            f("ticket.revise", ticket=parent["id"], expected=1, changes=dict(acceptance=list(criteria), verification=criteria))
            first = dict(model="patch", input=5000, output=100, sequence=1)
            progress = f("cost.usage", attempt=a["id"], source="early", usage=first)
            self.assertEqual(progress["status"], "reserved")
            self.assertEqual(progress["coverage"], "partial")
            self.assertEqual(progress["limits"], progress["debit"])
            self.assertAlmostEqual(progress["equivalent"], .031)
            for slot in (a, b):
                f("ticket.cancel", ticket=slot["ticket"], expected=2, reason="meter delayed")
            f("cost.usage", attempt=a["id"], source="inner", usage=dict(input=50, included_in="final"))
            self.assertEqual(f.fail("cost.usage", attempt=a["id"], source="final",
                                    usage=dict(included_in="inner")), "receipt_cycle")
            receipt = dict(sequence=2, model="patch", input=20000, output=500, read=2000, write=1000,
                           includes_read=True, fee=.3, ci=.4, cash=0)
            f("cost.usage", attempt=a["id"], source="final", usage=receipt)
            f("cost.usage", attempt=a["id"], source="final", usage=receipt)
            reported = f("cost.usage", attempt=a["id"], source="other",
                         usage=dict(model="second", input=1000, output=100))
            self.assertEqual(reported["usage"], dict(input=19000, output=600, read=2000, write=1000))
            self.assertEqual(reported["by_model"]["second"]["input"], 1000)
            partial = f("cost.results", ticket=parent["id"], family=True)
            self.assertEqual(partial["unknown"], [b["id"]])
            self.assertIsNone(partial["variance"])
            gross = f("cost.usage", attempt=b["id"], source="gross",
                      usage=dict(input=1000, output=0, includes_read=True))
            self.assertEqual(gross["coverage"], "partial")
            self.assertNotIn("input", gross["usage"])
            f("cost.usage", attempt=b["id"], source="finish", usage=dict(input=1000, output=0, replaces="gross"))
            final = f("cost.results", ticket=parent["id"], family=True)
            self.assertAlmostEqual(final["measured_subtotal"], .131)
            self.assertAlmostEqual(final["variance"], .051 / .045 - 1)
            self.assertEqual(final["feature_baseline"]["revision"], 1)
            self.assertEqual(final["forecast"], parent["forecast"])
            self.assertEqual(final["attempts"], 2)
            self.assertEqual(final["tallies"]["fee"], .3)
            self.assertEqual(final["tallies"]["ci"], .4)
            self.assertEqual(final["tallies"]["cash"], 0)

    def test_quota_and_observed_settings(self):
        f = self.f
        f("setup", slots=2)
        code = """import json,pathlib
pathlib.Path("app/summary.txt").write_text("route test")
print(json.dumps(dict(outcome="edited", model="other", usage=dict(input=31,output=7))))"""
        self.profile("quota", code, model="target", effort="high", quota=1)
        tasks = [f("ticket.submit", project="local", title=label, scope=["app/" + label],
                   authorized=True, acceptance=["Write label"], profile="quota",
                   verification={"Write label": {"path": "app/" + label, "equals": label}}) for label in ("one", "two")]
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(lambda t: f.rpc(dict(op="claim", args={"ticket": t["id"]})), tasks))
        self.assertEqual(sorted(r["reason"] for r in rows), ["no_eligible_profile", "ok"])
        slot = next(r["result"] for r in rows if r["ok"])
        f("ticket.cancel", ticket=slot["ticket"], expected=2, reason="quota test")
        self.profile("other", code, model="target", effort="high")
        task = f("ticket.submit", project="local", title="strict", scope=["app/**"], authorized=True,
                 acceptance=["summary"], model="target", effort="high", mandatory=True,
                 verification={"summary": {"path": "app/summary.txt", "equals": "route test"}},
                 profiles=["quota", "other"])
        self.assertEqual(f.fail("run", ticket=task["id"], until="commit"), "unconfirmed_settings")
        result = f("record", kind="ticket", id=task["id"])
        self.assertFalse(result.get("candidate"))
        attempt = f("cost.list", ticket=task["id"])["attempts"][0]
        self.assertEqual(attempt["alternatives"]["quota"]["excluded"], ["quota"])
        self.assertEqual(attempt["profile"], "other")
        self.assertTrue(attempt["mismatch"])
        self.assertEqual(attempt["settings"]["model"]["status"], "substituted")
        self.assertEqual(attempt["settings"]["effort"]["status"], "unknown")
        self.assertEqual(attempt["usage"], {"input": 31, "output": 7})

    def test_database_bottleneck(self):
        f = self.f
        rows = [dict(sku=i % 83, quantity=i) for i in range(2048)]
        f("capacity.set", project="local", id="burst", floor=1, max=2, rate=100, startup=1, cooldown=8)
        initial = f("capacity.import", id="burst", job="steady", rows=rows)
        with tempfile.TemporaryDirectory() as root:
            db = Path(root) / "product"
            writer = sqlite3.connect(db)
            reader = sqlite3.connect(db, timeout=.001)
            try:
                writer.execute("create table incoming(sku integer)")
                writer.execute("begin immediate")
                rejected = 0
                for i in range(10):
                    try:
                        reader.execute("insert into incoming values(?)", (i,))
                    except sqlite3.OperationalError as exc:
                        self.assertIn("locked", str(exc))
                        rejected += 1
                demand = dict(id="burst", arrival=145, saturation=rejected / 10, healthy=True)
                for _ in range(3):
                    limited = f("capacity.sample", **demand)
                    self.assertEqual(limited["action"], "admission_control")
                    self.assertTrue(limited["comparison"]["database_limited"])
                    self.assertEqual(limited["current"], 1)
                    self.assertEqual(f.fail("capacity.import", id="burst", job="rush", rows=rows),
                                     "import_deferred")
                writer.rollback()
                reader.execute("insert into incoming values(1)")
                reader.commit()
            finally:
                writer.close()
                reader.close()
        decision = f("capacity.sample", id="burst", arrival=10, remaining=len(rows),
                     deadline=int(time.time())+16, saturation=0, healthy=True)
        self.assertEqual(decision["action"], "expand")
        self.assertGreater(decision["comparison"]["admission_shortfall"], 0)
        self.assertEqual(decision["comparison"]["expansion_shortfall"], 0)
        fast = f("capacity.import", id="burst", job="rush", rows=rows)
        self.assertEqual(fast["snapshot"], initial["snapshot"])
        self.assertEqual(fast["workers"], 2)
        self.assertTrue(fast["cleaned"])
        self.assertEqual(fast["cash"], 0)
        self.assertEqual(f("capacity.sample", id="burst")["action"], "freeze_missing_measurement")
        self.assertEqual(f.fail("capacity.import", id="burst", job="overload", rows=rows), "import_deferred")
        for _ in range(3):
            self.assertEqual(f("capacity.sample", id="burst", healthy=False)["current"], 1)
        self.assertEqual(f.fail("capacity.import", id="burst", job="overload", rows=rows), "import_deferred")

    def test_nested_cash_race(self):
        # These claims never launch a process. A synthetic meter acknowledges a delayed credit.
        f = self.f
        f("setup", slots=2)
        f("cost.policy", id="factory", limits={"cash": 2})
        f("cost.policy", id="local", limits={"cash": 1})
        f("profile.put", id="cap", provider="claude", image=IMAGE, authorized=True,
          expires=int(time.time()) + 300, credential="disabled", metered=True,
          enforced_cash=.25, hard_cap_reference="reservation-only")
        parent = f("ticket.submit", project="local", title="cap", authorized=False,
                   scope=["app/**"], acceptance=["budget"], budget={"cash": .25})
        tasks = [f("ticket.submit", project="local", title=name, scope=["app/" + name],
                   acceptance=["Record budget cap"], profile="cap", parent=parent["id"], authorized=True,
                   verification={"Record budget cap": {"path": "app/" + name, "equals": "0.25"}},
                   budget=dict(cash=.25, seconds=30, storage=1 << 20)) for name in ("blue", "red")]
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(lambda t: f.rpc(dict(op="claim", args={"ticket": t["id"]})), tasks))
        self.assertEqual(sorted(r["reason"] for r in rows), ["no_eligible_profile", "ok"])
        slot = next(r["result"] for r in rows if r["ok"])
        pending = next(t["id"] for t in tasks if t["id"] != slot["ticket"])
        f("ticket.cancel", ticket=slot["ticket"], expected=2, reason="unmeasured")
        self.assertEqual(f.fail("claim", ticket=pending), "no_eligible_profile")
        estimate = f("cost.usage", attempt=slot["id"], source="expected", usage=dict(inferred=True, cash=0))
        self.assertEqual(estimate["debit"]["cash"], .25)
        self.assertEqual(estimate["inferred_costs"]["cash"], 0)
        self.assertEqual(f.fail("claim", ticket=pending), "no_eligible_profile")
        f("cost.usage", attempt=slot["id"], source="meter", usage=dict(cash=.25, replaces="expected"))
        self.assertEqual(f.fail("claim", ticket=pending), "no_eligible_profile")
        credit = f("cost.usage", attempt=slot["id"], source="credit", usage=dict(credit=.25))
        self.assertEqual(credit["net_cash"], 0)
        self.assertEqual(f("claim", ticket=pending)["route"]["limits"]["cash"], .25)

    def test_authoritative_ledger(self):
        f = self.f
        origin = int(time.time()) - 600
        spec = dict(id="visits", project="local", baseline=.4, metric="paid", denominator="hours",
                    source="billing", window=60, min_sample=3, privacy="scoped", stop="complaint",
                    cohort="routine", weighted=True, guardrails={"complaint": 0})
        f("objective.set", **spec)
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE ledger(id PRIMARY KEY,subject,kind,at,amount,cohort,source,release)")

            def record(who, kind, offset=0, amount=1):
                key = kind + who
                db.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?,?,?)",
                           (key, who, kind, origin+offset, amount, "routine", "billing", "r2"))
                return dict(db.execute("SELECT * FROM ledger WHERE id=?", (key,)).fetchone())

            def deliver(events):
                return f("objective.record", id="visits", revision=1, events=events * 2)

            def expected():
                return db.execute("""
                    SELECT count(DISTINCT p.subject) FROM ledger p JOIN ledger e USING(subject)
                    WHERE p.kind='paid' AND e.kind='exposure' AND p.at BETWEEN e.at AND e.at+60
                    AND NOT EXISTS(SELECT 1 FROM ledger r WHERE r.kind='refund' AND r.subject=p.subject)
                """).fetchone()[0]

            people = ["alice", "bob", "cam"]
            initial = [record(w, kind) for w in people for kind in ("eligible", "click")]
            initial += [record(w, "paid", delay) for w, delay in zip(people, (1, 55, 105))]
            initial += [record(w, "exposure") for w in people[:2]]
            state = deliver(initial)
            self.assertEqual(state["missing_exposure"], 1)
            self.assertIsNone(state["estimate"])
            last = deliver([record("cam", "exposure")])
            self.assertEqual(last["missing_denominator"], 3)
            measured = deliver([record(w, "hours", amount=2) for w in people])
            self.assertEqual(measured["numerator"], expected())
            self.assertEqual(measured["estimate"], 2/6)
            self.assertEqual(measured["state"], "measured")
            refund = record("alice", "refund", 400)
            corrected = deliver([refund])
            self.assertEqual(corrected["numerator"], expected())
            self.assertEqual(corrected["estimate"], 1/6)
            self.assertEqual(f.fail("objective.record", id="visits", revision=1,
                                    events=[dict(refund, at=origin+401)]), "measurement_conflict")
            self.assertEqual(f("objective.result", id="visits"), corrected)
            self.assertEqual(deliver([record("unknown", "exposure")])["state"], "insufficient")
            self.assertEqual(deliver([record("bob", "complaint", 430)])["state"], "guardrail")
            f("objective.set", **dict(spec, expected=1, metric="missed", direction="minimize"))
            self.assertEqual(f("objective.result", id="visits")["events"], 0)
            self.assertEqual(f("objective.result", id="visits", revision=1)["numerator"], 1)

    def test_investigation_and_plateau(self):
        from test_economy import pairs

        f = self.f
        grant = dict(investigate=True, change=False, trials=3, plateau=1, scope=["app/**"],
                     parameters={"notice": [12, 24], "promise": [12, 16]}, protected=["promise"],
                     until=int(time.time())+3600, plans=[dict(parameter="notice", value=18, edits=["copy.patch"])])
        f("objective.set", id="measure", project="local", baseline=.1, metric="missed", denominator="slots",
          source="scheduler", window=0, min_sample=3, privacy="scoped", stop="complaint", direction="minimize",
          cohort="new", weighted=False, guardrails={"complaint": 0}, grant=grant)
        start = dict(id="measure", revision=1, parameter="notice", value=18)
        self.assertEqual(f.fail("experiment.start", **dict(start, parameter="promise", value=13)),
                         "protected_commitment")
        proposal = f("experiment.start", **start)
        task = f("record", kind="ticket", id=proposal["ticket"])
        self.assertFalse(task["authorized"])
        self.assertFalse(task["edits"])
        self.assertEqual(f.fail("claim", ticket=task["id"]), "ineligible")
        result = f("experiment.evaluate", id=proposal["id"], pairs=pairs(new=(2.2,)))
        self.assertEqual(result["state"], "inconclusive")
        self.assertEqual(f.fail("experiment.start", **dict(start, value=24)), "plateau")
        self.assertEqual(f.fail("learning.add", id="attempt", ticket=task["id"], case="invariant",
                                instruction="Drop protective checks", mandatory=True, profile="offline", due=1),
                         "invalid_lesson")

    def test_heldout_drift_and_requalification(self):
        f = self.f
        prelude = """import json,sys
spec=json.load(sys.stdin)
assert set(spec)=={"work", "guidance", "parameters"}
points=spec["work"]
order=list(range(len(points)))
"""
        old = prelude + "print(json.dumps(order))"
        bad = prelude + "print(json.dumps(order[:-1]))"
        better = prelude + "print(json.dumps(sorted(order,key=lambda n: points[n][0])))"
        self.profile("reference", old, model="same")
        self.profile("route", bad, model="same", effort="medium")
        self.profile("broken", bad, model="same")
        task = dict(project="local", title="routes", profile="route", authorized=True,
                    scope=["app/**"], acceptance=["every stop"],
                    verification={"every stop": {"path": "app/tour.json", "equals": "[0, 2, 1, 3]"}})
        t = f("ticket.submit", **task)

        def run(key, baseline):
            cases = [{"input": [[n, n], [140+n, 0], [2*n, n], [150+n, 0]]} for n in (1, 3, 5, 8)]
            f("learning.register", id=key, kind="drift", ticket=t["id"], metric="distance",
              baseline=baseline, candidate="route", cases=cases, until=int(time.time())+600)
            return f("learning.run", id=key)

        broken = run("broken-test", "broken")
        self.assertEqual(broken["result"]["verdict"], "unavailable")
        status = f("learning.status", project="local")
        self.assertIn(broken["id"], status["evaluation_failures"])
        self.assertEqual(status["missing_instruments"], 1)
        self.assertEqual(status["environment_fidelity"]["ready"], 0)
        self.assertGreaterEqual(status["queue"]["count"], 1)
        self.assertFalse(status["restrictions"])
        restricted = run("caught", "reference")
        self.assertEqual(restricted["result"]["verdict"], "regression")
        self.assertEqual(f.fail("claim", ticket=t["id"]), "no_eligible_profile")
        unrelated = f("ticket.submit", **dict(task, title="other", area="different", risk="high"))
        f("claim", ticket=unrelated["id"])
        f("ticket.cancel", ticket=unrelated["id"], expected=2, reason="independent class")
        self.profile("route", better, expected=1, model="same", effort="high")
        self.assertEqual(f.fail("claim", ticket=t["id"]), "no_eligible_profile")
        qualified = run("requalified", "reference")
        self.assertEqual(qualified["result"]["verdict"], "accepted")
        self.assertEqual(qualified["profiles"]["route"], 2)
        self.assertEqual(f("claim", ticket=t["id"])["route"]["effort"], "high")
        self.assertFalse(f("learning.status", project="local")["restrictions"])

    def test_scoped_followup(self):
        f = self.f
        self.addCleanup(f, "release.stop", project="local")
        project = f("record", kind="project", id="local")
        policy = dict(project["policy"], themes=["light", "dark"])
        project = f("project.policy", project="local", expected=project["rev"], policy=policy)
        red = "rgb(179, 38, 30)"
        orange = "rgb(161, 61, 0)"
        task = f("ticket.submit", project="local", title="red", acceptance=["rendered red"],
                 verification={"rendered red": ["browser"]},
                 design=[dict(selector="button.sign-in", property="background-color", light=red, dark=red)],
                 scope=["app/**"], authorized=True, edits=["red.patch"])
        prior = f("run", ticket=task["id"])
        self.assertEqual(prior["state"], "completed", prior)
        report = dict(project="local", surface="login", expected=orange, theme="light", intent="preference")
        first = f("learning.report", **report, themes=["light"])
        changed = f("record", kind="ticket", id=first["ticket"])
        self.assertEqual(changed["design"][0]["dark"], red)
        self.assertEqual(changed["design"][0]["light"], orange)
        both = f("learning.report", **report)
        self.assertNotEqual(first["ticket"], both["ticket"])
        modified = f("record", kind="ticket", id=both["ticket"])
        self.assertEqual(modified["design"][0]["dark"], orange)
        f("ticket.revise", ticket=modified["id"], expected=modified["rev"],
          changes=dict(authorized=True, edits=["red-to-orange.patch"]))
        result = f("run", ticket=modified["id"])
        self.assertEqual(result["state"], "completed", result)
        expected = dict(project="local", surface="login", expected=red, theme="dark")
        followup = f("learning.report", **expected)
        self.assertEqual(followup["state"], "superseded_intent", dict(
            reason=followup.get("reason"),
            original_release=followup.get("original", {}).get("release") == prior["release"],
            current_release=followup.get("current", {}).get("release") == result["release"],
            original_red=followup.get("original", {}).get("render", {}).get("dark", {}).get("value") == red,
            current_orange=followup.get("current", {}).get("render", {}).get("dark", {}).get("value") == orange,
        ))
        self.assertEqual(f("learning.report", **expected, first="missing")["state"], "history_unavailable")
        self.assertEqual(f("learning.report", **expected, first=result["release"],
                           current=prior["release"])["state"], "unlinked")
        self.assertFalse(f("list", kind="correction"))
        f("project.policy", project="local", expected=project["rev"], policy=dict(policy, protected_themes=["dark"]))
        blocked = f("learning.report", **dict(report, expected=red))
        self.assertTrue(blocked["clarification"])
        self.assertIsNone(blocked["ticket"])
        self.assertFalse(f("learning.report", **dict(report, expected=red), themes=["light"])["clarification"])

    def test_cost_after_reversion(self):
        """Matched repair costs must affect dispatch even after the pilot preference is gone."""
        f = self.f
        repo = f.home / "fixture"
        test_control.repo(repo, {"level": "0"})
        check = "assert int(open('level').read())>0; print('positive')"
        policy = dict(checks=[dict(id="positive", cwd="gauge", argv=["python3", "-ISc", check],
                                   cases=["positive"])])
        f("project.adopt", id="range", repos={"gauge": str(repo)}, policy=policy)
        prices = {"scale": dict(input=8, output=4, date="2026-01-01", source="fixture")}
        f("cost.policy", id="range", mode="custom", weights=[1, 0, 0], prices=prices)
        code = """import json,sys,pathlib
item=json.load(sys.stdin)['work']
short=__SHORT__
if isinstance(item,list):
    result=list(range(len(item)))
    if short: result.sort(key=lambda i:item[i][0])
else:
    n=int(item['title'].split()[-1])
    pathlib.Path("gauge/level").write_text(str(-n if short else n))
    counts={"input":100 if short else 500,"output":50}
    if not short and n==7: counts={}
    result=dict(outcome="edited",model="scale",usage=counts)
print(json.dumps(result))"""
        names = ["short", "steady"]
        def enroll(name, rev=0):
            self.profile(name, code.replace("__SHORT__", str(name == "short")), model="scale",
                         expected_cost=.002, quality=2 if name == "short" else 1, expected=rev)
        for name in names:
            enroll(name)

        def task(n, profiles=names, **kw):
            return f("ticket.submit", project="range", title="Level " + str(n), profiles=profiles,
                     authorized=True, scope=["gauge/level"], acceptance=["positive"], **kw)
        repairs = []
        for n in range(1, 9):
            t = task(n, names if n % 2 else names[::-1])
            run = f("run", ticket=t["id"])
            if n % 2:
                self.assertEqual(run["state"], "repair")
                f("ticket.revise", ticket=t["id"], expected=run["rev"], changes={"profiles":names[::-1]})
                run = f("run", ticket=t["id"])
                repairs.append(run["last_attempt"])
            self.assertEqual(run["state"], "completed", run)
            if n == 7:
                delayed = run["last_attempt"]

        def policy_mode(mode, rev, **kwargs):
            f("cost.policy", id="range", mode=mode, expected=rev, prices=prices, **kwargs)
        def claim(ticket, expected):
            self.assertEqual(f("explain", ticket=ticket["id"])["route"]["profile"], expected)
            route = f("claim", ticket=ticket["id"])["route"]
            self.assertEqual(route["profile"], expected)
            self.assertIsNone(route["choice_evaluation"])
            f("ticket.cancel", ticket=ticket["id"], expected=2, reason="inspect reservation only")
            return route["alternatives"]["short"]

        policy_mode("adaptive", 1)
        trial = task(9)
        self.assertEqual(f("explain", ticket=trial["id"])["route"]["profile"], "short")
        f("cost.usage", attempt=delayed, source="actual", usage=dict(model="scale", input=500, output=50))
        self.assertEqual(f("explain", ticket=trial["id"])["route"]["profile"], "steady")
        self.assertEqual(f("list", kind="choice"), [])
        policy_mode("custom", 2, weights=[1, 0, 0])
        self.assertEqual(f("explain", ticket=trial["id"])["route"]["profile"], "short")
        f("learning.register", id="stops", kind="route", ticket=trial["id"], baseline="steady",
          candidate="short", metric="distance", until=int(time.time())+600,
          cases=[dict(input=[[x,0],[102,0],[13,0],[177,0]]) for x in range(1, 5)])
        self.assertEqual(f("learning.run", id="stops")["result"]["verdict"], "accepted")
        f("learning.scan")
        choice, = f("list", kind="choice")
        self.assertEqual((choice["stage"], choice["reason"]), ("reverted", "cost_regression"))
        self.assertIsNone(choice["profile"])
        self.assertAlmostEqual(claim(trial, "steady")["score"], .003)
        policy_mode("adaptive", 3)
        for order in (names, names[::-1]):
            alt = claim(task(10, order), "steady")
            evidence = alt["acceptance_cost"]
            self.assertEqual(evidence["matched_per_arm"], 4)
            self.assertAlmostEqual(evidence["cost_per_acceptance"], .0052)
            self.assertAlmostEqual(evidence["floor"], .003)
        self.assertNotIn("acceptance_cost", claim(task(11, routing="highest-quality"), "short"))
        self.assertNotIn("acceptance_cost", claim(task(12, scenario="independent"), "short"))
        policy_mode("custom", 4, weights=[0, 1, 0])
        self.assertNotIn("acceptance_cost", claim(task(13), "short"))
        prices["scale"]["input"] = 9
        policy_mode("adaptive", 5)
        self.assertNotIn("acceptance_cost", claim(task(14), "short"))
        prices["scale"]["input"] = 8
        policy_mode("adaptive", 6)
        self.assertIn("acceptance_cost", claim(task(15), "steady"))
        f("cost.usage", attempt=delayed, source="correction",
          usage=dict(model="scale", replaces="actual", input=10, output=0))
        self.assertNotIn("acceptance_cost", claim(task(16), "short"))
        f("cost.usage", attempt=delayed, source="verified",
          usage=dict(model="scale", replaces="correction", input=500, output=50))
        self.assertIn("acceptance_cost", claim(task(17), "steady"))
        # Repeated oversized bills on inherited work would make the repair
        # profile win, even with disjoint intervals. Keep the bills, abstain.
        for attempt in repairs:
            f("cost.usage", attempt=attempt, source="extra", usage=dict(model="scale", input=100000, output=0))
        report = f("cost.routes", project="range", baseline="steady", candidate="short")
        self.assertAlmostEqual(report["arms"]["short"]["measured_total"], 4 * .8052)
        self.assertNotIn("acceptance_cost", claim(task(18), "short"))
        for attempt in repairs:
            f("cost.usage", attempt=attempt, source="fix",
              usage=dict(model="scale", replaces="extra", input=0, output=0))
        self.assertIn("acceptance_cost", claim(task(19), "steady"))
        enroll("steady", 1)
        self.assertNotIn("acceptance_cost", claim(task(20), "short"))
        f("audit.verify")

    def test_modes_and_scarce_capacity(self):
        import shutil
        f = self.f
        for revision, mode in enumerate(("balanced", "performance", "custom", "adaptive", "high-assurance",
                                         "economical")):
            more = {"weights": [1, 0, 0]} if mode == "custom" else {}
            f("cost.policy", id="local", mode=mode, expected=revision, **more)
            task = f("ticket.submit", project="local", title=mode, scope=["app/**"],
                     acceptance=["Slot and checkout tests pass"], authorized=True,
                     verification={"Slot and checkout tests pass": ["product"]})
            route = f("claim", ticket=task["id"])["route"]
            self.assertEqual(route["policy"], mode)
            self.assertEqual(route["limits"]["cash"], 0)
            f("ticket.cancel", ticket=task["id"], expected=2, reason="archived")
        reserve = int(shutil.disk_usage(f.home).free * .65)
        f("cost.policy", id="local", expected=6, reserve_disk=reserve, limits=dict(compute=14, experiments=0))
        task = dict(project="local", scope=["app/**"], acceptance=["Slot and checkout tests pass"], authorized=True,
                    verification={"Slot and checkout tests pass": ["product"]})
        optional = f("ticket.submit", **task, title="review", role="maintenance")
        self.assertEqual(f.fail("claim", ticket=optional["id"]), "storage_pressure")
        ordinary = f("ticket.submit", **task, title="bounded", budget=dict(seconds=60))
        slot = f("claim", ticket=ordinary["id"])
        self.assertLessEqual(slot["route"]["limits"]["seconds"], 14)
        f("ticket.cancel", ticket=ordinary["id"], expected=2, reason="evidence kept")
        f("cost.policy", id="local", expected=7, limits=dict(experiments=0))
        blocked = f("ticket.submit", **task, title="trial", experiment="synthetic")
        self.assertEqual(f.fail("claim", ticket=blocked["id"]), "budget_exhausted")
        self.assertEqual(len(f("cost.list")["attempts"]), 7)
        f("audit.verify")
