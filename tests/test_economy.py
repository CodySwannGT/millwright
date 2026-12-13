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

    def intent(self, title, **kw):
        return self.f(
            "ticket.submit",
            project="lab",
            title=title,
            scope=["app/**"],
            acceptance=[title],
            authorized=True,
            **kw,
        )

    def run_change(self, title, patch, **kw):
        f = self.f
        t = self.intent(title, edits=[patch + ".patch"], **kw)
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
        f("ticket.revise",ticket=child["id"],expected=1,changes=dict(acceptance=["a","b","c"]))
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
        f("learning.compare", ticket=f("record",kind="lesson",id="style")["ticket"], kind="guidance", lesson="style", pairs=pairs(broken=True))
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

    def test_j2_followup(self):
        f = self.f
        self.addCleanup(f, "release.stop", project="lab")
        red = "rgb(179, 38, 30)"
        first = self.intent("Red sign-in button in both themes", edits=["copy.patch"])
        f("ticket.revise", ticket=first["id"], expected=1, changes=dict(
            acceptance=[f"Rendered {theme} sign-in background-color {red}" for theme in ("light","dark")]))
        first = f("run", ticket=first["id"])
        unsupported = f("learning.report", project="lab", first=first["release"], surface="login",
                        theme="dark", expected="rgb(1, 2, 3)")
        self.assertEqual(unsupported["state"], "unconfirmed_commitment")
        self.assertFalse(f("list",kind="correction"))
        report = dict(project="lab", theme="dark", expected=red, first=first["release"])
        issue = f("learning.report", surface="login", **report)
        self.assertEqual(issue["state"], "incomplete")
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
        self.assertEqual(f("reproduce", bundle=result["id"])["state"], "verified_locally")
        slot = f("record", kind="attempt", id=t["attempt"])
        t = f("run", ticket=t["id"], **{"continue": slot["fence"]})
        self.assertEqual(t["state"], "observing", t)
        self.assertEqual(
            f("release.observe", release=t["release"], event="unknown", samples=0)["state"], "paused"
        )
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
        t = f(
            "ticket.submit",
            project="trial",
            title="Order the stops",
            profiles=["dispatch", "sorted"],
            scope=["app/**"],
            acceptance=["all stops"],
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

    def test_removal(self):
        f = self.f
        self.profile(
            "local",
            """if isinstance(work,dict):
    from pathlib import Path
    Path('app/summary.txt').write_text(work['title'])
    print(json.dumps(dict(outcome='edited')))
else:
    print(json.dumps(sum(work)))""",
        )
        t = f(
            "ticket.submit",
            project="trial",
            title="Write summary",
            profile="local",
            scope=["app/**"],
            acceptance=["save title"],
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
        t = f("run", ticket=t["id"], until="commit")
        f("ticket.cancel", ticket=t["id"], expected=t["rev"], reason="retained guidance example")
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
        )
        result = f("learning.scan")["evaluation"]
        self.assertEqual(result["result"]["verdict"], "accepted", result)
        self.assertFalse(f("record", kind="lesson", id="style")["active"])

    def test_distribution(self):
        from copy import deepcopy

        upstream = self.f
        origin = Factory()
        local = Factory()
        self.addCleanup(origin.close)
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
                         title=title, acceptance=["visit all stops"], authorized=True)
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
        adoption=local("learning.qualify",envelope=envelope,**args)
        self.assertEqual(adoption["state"], "accepted", adoption)
        self.assertEqual(local("learning.qualify",envelope=envelope,**args), adoption)
        self.assertEqual(local("claim",ticket=t["id"])["route"]["profile"], "sorted")
        local("ticket.cancel",ticket=t["id"],expected=2,reason="rehearse revocation")
        local("learning.pin",enabled=False,expected=1,**identity)
        self.assertEqual(local("claim",ticket=task("After revocation")["id"])["route"]["profile"], "simple")
