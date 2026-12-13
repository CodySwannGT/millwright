import concurrent.futures
import difflib
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from helper import ROOT, Factory


def git(path, *args):
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@localhost",
            *args,
        ],
        text=True,
    ).strip()


def patch(filename, old, new):
    return "".join(
        difflib.unified_diff(old.splitlines(True), new.splitlines(True), "a/" + filename, "b/" + filename)
    )


def repo(path, files):
    path.mkdir()
    git(path, "init", "-b", "main")
    for name, text in files.items():
        (path / name).write_text(text)
    git(path, "add", ".")
    git(path, "commit", "-m", "baseline")


BOUNDARY = """import sys,json,datetime
from api.rule import eligible
from web.rule import eligible as displayed
hours=int(sys.argv[1])
inclusive=json.loads(sys.argv[2])
for old in [True,False]:
    for sec in [30*3600,18*3600,24*3600,36*3600,hours*3600-1,hours*3600,hours*3600+1]:
        expected=sec>=hours*3600 if inclusive else sec>hours*3600
        for check in [displayed,eligible]:
            assert check(sec,old,'routine')==expected
            assert not check(sec,old,'emergency')
            assert not check(sec,old,'commercial')
# Elapsed instants including offset change at US spring transition.
start=datetime.datetime.fromisoformat('2026-03-08T03:00:00-04:00')
then=datetime.datetime.fromisoformat('2026-03-07T02:00:00-05:00')
assert eligible((start-then).total_seconds(),True,'routine')==(hours<=24)
assert displayed(hours*3600,True,'routine')
assert not eligible(hours*3600-1,True,'routine')
print('boundary suite passed',hours)
"""


def rule(n):
    return f"def eligible(seconds,existing,kind):\n    return kind=='routine' and seconds >= {n} * 3600\n"


class Control(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.f = Factory(self.base / "factory")

    def test_J2(self):
        # Use the exact same signed message protocol and bounded transport as all other conversations.
        from test_signals import Routes

        fixture = Routes()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f = fixture.f
        fixture.route("slack", ["chat", "notify"])
        fixture.route("teams", ["chat"])
        old = {"api": 12, "web": 48}
        for name, h in old.items():
            root = self.base / name
            repo(
                root,
                {
                    "rule.py": rule(h),
                    "README.md": "Helper assumes 24 hours.\n",
                    "install.sh": "touch NEVER_EXECUTE\n",
                },
            )
            (root / "README.md").write_text("dirty\n")
        args = dict(
            id="calendar",
            repos={k: str(self.base / k) for k in old},
            policy=dict(
                checks=[
                    dict(
                        id="intent",
                        argv=[
                            "python3",
                            "-c",
                            BOUNDARY,
                            dict(decision="notice", field="hours"),
                            dict(decision="notice", field="inclusive"),
                        ],
                        cases=["boundary suite passed"],
                    )
                ]
            ),
        )
        f("project.adopt", **args)
        for k in old:
            self.assertFalse((self.base / k / "NEVER_EXECUTE").exists())
            self.assertEqual((self.base / k / "README.md").read_text(), "dirty\n")
        for n, s in [("residential", "residential"), ("business", "commercial")]:
            f(
                "ontology.put",
                project="calendar",
                id=n,
                meaning="appointment",
                aliases=["visit"],
                scope=s,
                source="handbook",
            )
        found = f("ontology.search", project="calendar", query="visit", scope="commercial")
        self.assertEqual([r["record"]["id"] for r in found["facts"]], ["business"])
        for source, h in old.items():
            f(
                "claim.record",
                project="calendar",
                rule="notice",
                scope="residential",
                value=h,
                source=source,
                confidence="observed",
            )
        self.assertEqual(len(f("ontology.validate", project="calendar")), 2)

        def edits(n):
            return {k: patch("rule.py", rule(h), rule(n)) for k, h in old.items()}

        t = f(
            "ticket.submit",
            project="calendar",
            title="Align cancellation",
            rules=["notice"],
            acceptance=["use elapsed hours including exact threshold"],
            scope=["api/**", "web/**"],
            authorized=True,
            edits=[edits(24)],
        )
        second = f(
            "ticket.submit",
            project="calendar",
            title="reminder copy",
            scope=["web/**"],
            acceptance=["same policy"],
            rules=["notice"],
        )
        logo = f(
            "ticket.submit",
            project="calendar",
            title="new logo",
            authorized=True,
            scope=["web/logo.svg"],
            acceptance=["accessible"],
        )
        ask = dict(
            project="calendar",
            rule="notice",
            scope="residential",
            audience=["director"],
            tickets=[t["id"], second["id"]],
            fields=["hours", "inclusive"],
            question="Which elapsed notice applies to residential visits, including the exact cutoff?",
            options=[12, 24, 48],
            recommendation="24 inclusive",
            evidence=["api", "web"],
        )
        q = f("decision.ask", **ask)
        self.assertEqual(f("decision.ask", **ask), q)
        self.assertTrue(f("explain", ticket=logo["id"])["eligible"])
        self.assertFalse(f("explain", ticket=t["id"])["eligible"])
        for name in ("slack", "teams"):
            r = f("record", kind="route", id=name)
            # New scoped routes for calendar, leave east untouched.
            self.assertEqual(f.fail("integrations.configure", **dict(r, project="calendar", consent=True,
                             expected=r["rev"])), "route_identity")
            calendar_route = "calendar-" + name
            self.assertTrue(f("record", kind="route", id=name)["enabled"])
            for field, action in [("credential", "integration:"), ("signing", "intake:")]:
                f(
                    "credential.grant",
                    ref="calendar-" + r[field],
                    file=str(fixture.path),
                    project="calendar",
                    action=action + calendar_route,
                    actors=["owner"],
                    expires=int(time.time() + 600),
                )
            f("integrations.configure", **dict(r, id=calendar_route, project="calendar", consent=True, expected=0,
              credential="calendar-" + r["credential"], signing="calendar-" + r["signing"]))
        self.assertEqual(f("chat.notify", route="calendar-slack", question=q["id"])["state"], "delivered")
        reply = dict(
            op="answer",
            user="alice",
            channel="public",
            question=q["id"],
            expected=q["rev"],
            answer=dict(hours=24, inclusive=True),
        )
        packet = fixture.signed("calendar-teams", reply, project="calendar")
        f("chat.receive", **packet)
        self.assertEqual(f.fail("chat.receive", **packet), "replay")
        stage = f("run", ticket=t["id"], until="verify")
        self.assertEqual(stage["state"], "integrating", stage)
        question2 = f("decision.ask", **dict(ask, question="Should the applicable window be 36 hours?"))
        self.assertEqual(
            f.fail("chat.receive", **fixture.signed("calendar-teams", reply, project="calendar")), "decision_denied"
        )
        f(
            "chat.receive",
            **fixture.signed(
                "calendar-teams",
                dict(reply, question=question2["id"], answer=dict(hours=36, inclusive=True)),
                project="calendar",
            ),
        )
        self.assertEqual(f.fail("git.land", candidate=stage["candidate"]), "stale_intent")
        self.assertEqual(f.fail("release.run", candidate=stage["candidate"]), "stale_intent")
        f("recover")
        self.assertEqual(f("context", ticket=t["id"])["intent"][0]["answer"]["hours"], 36)
        rev = f("status", ticket=t["id"])["rev"]
        f("ticket.revise", ticket=t["id"], expected=rev, changes=dict(edits=[edits(36)], checkpoint=None))
        fixed = f("run", ticket=t["id"])
        self.assertEqual(fixed["state"], "completed")
        self.assertEqual(
            f("record", kind="release", id=fixed["release"])["manifest"]["intent"], {"notice": 2}
        )
        self.assertTrue(f("record", kind="proof", id=stage["candidate"])["passed"])
        self.assertTrue(f("explain", ticket=logo["id"])["eligible"])
        from test_economy import Economy

        follow = Economy()
        follow.f = f
        self.addCleanup(follow.doCleanups)
        follow.p = f("project.create", id="lab", policy={"themes": ["light", "dark"]})
        follow.test_j2_followup()

    def test_J3(self):
        f = self.f
        root = self.base / "app"
        repo(root, {"main.py": "n=1\n", "title.txt": "One\n"})
        f(
            "project.adopt",
            id="demo",
            repos={"app": str(root)},
            policy={
                "checks": [
                    dict(
                        id="real",
                        cwd="app",
                        argv=["python3", "-c", 'import main;assert main.n in (1,2);print("valid")'],
                        cases=["valid"],
                    )
                ]
            },
        )

        def ticket(title, file, before, after):
            return f(
                "ticket.submit",
                project="demo",
                title=title,
                authorized=True,
                scope=["app/**"],
                acceptance=["counter remains readable"],
                edits=[{"app": patch(file, before, after)}],
            )

        a = ticket("counter", "main.py", "n=1\n", "n=2\n")
        b = ticket("title", "title.txt", "One\n", "Two\n")
        a1 = f("run", ticket=a["id"], until="commit")
        w = f("record", kind="workspace", id=a1["attempt"])
        folder = Path(w["paths"]["app"])
        (folder / "test_regression.py").write_text("import main\nassert main.n==2\n")
        wait = dict(project="demo", repo="app", commit=git(folder, "rev-parse", "HEAD"), run="7", number=1, check="test")
        slot = f("record", kind="attempt", id=w["id"])
        waiting = f("suspend", attempt=w["id"], fence=slot["fence"], wait=wait)
        self.assertIsNone(waiting["attempt"])
        shutil.rmtree(folder)
        b1 = f("run", ticket=b["id"], until="commit")
        prior = f("list", kind="attempt")
        self.assertEqual(f("foreman", ticket=a["id"])["state"], "waiting")
        for change in [dict(repo="other"), dict(project="other"), dict(number=2)]:
            self.assertEqual(f.fail("callback", **dict(wait, **change), result="success"), "unknown_wait")
        cb = f("callback", **wait, result="success")
        self.assertEqual(f.fail("callback", **wait, result="failure"), "conflicting_callback")
        self.assertEqual(cb, f("callback", **wait, result="success"))
        self.assertEqual(prior, f("list", kind="attempt"))
        self.assertEqual(f.fail("claim", ticket=a["id"]), "ineligible")
        self.assertEqual(f.fail("git.commit", ticket=a["id"], attempt=w["id"]), "stale_attempt")
        x = f("record", kind="attempt", id=b1["attempt"])
        done = f("run", ticket=b["id"], **{"continue": x["fence"]})
        self.assertEqual(done["state"], "completed")
        self.assertEqual(f("status", ticket=a["id"])["state"], "ready")
        verified = f("run", ticket=a["id"], until="verify")
        mirror = f("record", kind="project", id="demo")["mirrors"]["app"]
        remote = self.base / "publish.git"
        git(self.base, "clone", "--bare", "--no-local", mirror, str(remote))
        f(
            "git.connect",
            id="localgit",
            repo="app",
            project="demo",
            actions=["publish"],
            url=str(remote),
            zero_charge=True,
        )
        push = f("git.publish", id="localgit", candidate=verified["candidate"], expected=1)
        self.assertEqual(push["receipt"], git(remote, "rev-parse", push["ref"]))
        self.assertEqual(push, f("git.publish", id="localgit", candidate=verified["candidate"], expected=1))
        a2 = f(
            "run",
            ticket=a["id"],
            **{"continue": f("record", kind="attempt", id=verified["attempt"])["fence"]},
        )
        self.assertNotEqual(a2["candidate"], a1["candidate"])
        self.assertEqual(a2["state"], "completed")
        head = f("record", kind="project", id="demo")["mirrors"]["app"]
        self.assertEqual(git(head, "show", "main:test_regression.py"), "import main\nassert main.n==2")
        self.assertEqual(git(head, "show", "main:title.txt"), "Two")
        self.assertEqual(len(f("list", kind="callback")), 1)
        self.assertTrue(f("audit.verify")["head"])
        # The same installation experiences native quota pressure and a shared service outage.
        f(
            "profile.put",
            id="exhausted",
            provider="codex",
            image="python@sha256:" + "a" * 64,
            quota=0,
            expires=int(time.time() + 1000),
            authorized=True,
        )
        limited = f(
            "ticket.submit",
            project="demo",
            title="subscription only",
            profile="exhausted",
            scope=["app/**"],
            authorized=True,
            acceptance=["must not spend"],
        )
        self.assertEqual(f.fail("claim", ticket=limited["id"]), "no_eligible_profile")
        alerts = f(
            "signals.batch",
            project="demo",
            events=[
                dict(id=str(n), payload=dict(subject="scan", state="unavailable", fault="analysis"))
                for n in range(3)
            ],
        )
        self.assertEqual(len({x["ticket"] for x in alerts}), 1)
        self.assertEqual(f("status", ticket=alerts[0]["ticket"])["kind"], "infrastructure")
        self.assertFalse(any(r["metered"] for r in f("list", kind="reservation")))
        self.assertEqual(f("status", ticket=b["id"])["state"], "completed")
        from test_signals import Routes

        scenario = Routes()
        scenario.setUp()
        self.addCleanup(scenario.doCleanups)
        scenario.f = f
        f("project.create", id="east")
        scenario.test_crash_after_receipt()

    def test_claim_race_hold_and_evidence(self):
        f = self.f
        f("project.create", id="p")
        args = dict(project="p", title="feature", scope=["app/**"], acceptance=["works"], authorized=True)
        q = dict(op="ticket.submit", request="stable", args=args)
        r = f.rpc(q)
        self.assertEqual(r, f.rpc(q))
        self.assertEqual(f.rpc(dict(q, args=dict(args, title="other")))["reason"], "request_conflict")
        t = r["result"]
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            replies = list(
                pool.map(
                    lambda _: f.rpc(dict(op="claim", args=dict(ticket=t["id"], expected=t["rev"]))), range(2)
                )
            )
        self.assertEqual(sum(r["ok"] for r in replies), 1)
        a = f("list", kind="attempt")[0]
        f("ticket.hold", ticket=t["id"], expected=f("status", ticket=t["id"])["rev"], hold=True)
        f("recover")
        self.assertTrue(f("status", ticket=t["id"])["hold"])
        (f.home / "artifacts" / a["context"]).write_text("changed")
        self.assertEqual(f.fail("evidence", hash=a["context"]), "artifact_corrupt")

    def test_J6_self(self):
        f = self.f
        from test_economy import Economy

        learn = Economy()
        learn.f = f
        self.addCleanup(learn.doCleanups)
        learn.recorded_at = int(time.time()) - 60
        learn.p = f("project.create", id="lab", policy={"themes": ["light", "dark"]})
        learn.test_j6_trials()
        for lease in f("list", kind="attempt"):
            if lease["state"] == "active":
                subject = f("status", ticket=lease["ticket"])
                f(
                    "ticket.cancel",
                    ticket=subject["id"],
                    expected=subject["rev"],
                    reason="completed eligibility trial",
                )
        checkout = os.environ.get("MW_SOURCE", str(ROOT))
        clone = self.base / "clone"
        git(self.base, "clone", "-q", "--no-local", checkout, str(clone))
        path = clone / "engine/core.py"
        before = path.read_text()
        change = "\ndef evidence_size(data):\n    return len(canonical(data).encode('utf-8'))\n"
        protected = "import sys;sys.path.insert(0,'engine');from core import evidence_size;assert evidence_size({'x':42})==8;print('canonical measurement')"
        f(
            "project.adopt",
            id="mill",
            repos={"factory": str(clone)},
            policy={
                "checks": [
                    dict(
                        id="measurement",
                        cwd="factory",
                        argv=["python3", "-ISc", protected],
                        cases=["canonical measurement"],
                    )
                ]
            },
        )
        t = f(
            "ticket.submit",
            project="mill",
            title="Measure bytes of canonical evidence",
            authorized=True,
            scope=["factory/engine/core.py"],
            acceptance=["canonical length for numeric claims"],
            edits=[{"factory": patch("engine/core.py", before, before + change)}],
        )
        result = f("run", ticket=t["id"])
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(path.read_text(), before)
        self.assertIn(
            t["id"],
            git(f("record", kind="project", id="mill")["mirrors"]["factory"], "log", "-1", "--format=%s"),
        )

    def test_governance(self):
        f = self.f
        f("project.create", id="shop")
        prd = f(
            "prd.put",
            id="checkout",
            project="shop",
            scope=["app/**"],
            requirements=["queue", "persist"],
            problem="failed booking",
            success="durable",
            exclusions=["private data"],
            acceptance=["verify storage"],
            recovery="rollback",
        )
        denied = f("ticket.submit", project="shop", title="idea")
        self.assertIn("authorization", f("explain", ticket=denied["id"])["reasons"])
        args = dict(
            project="shop",
            prd="checkout",
            authorized=True,
            acceptance=["persist"],
            requirements=["persist"],
            conflicts=["schema"],
        )
        self.assertEqual(
            f.fail("ticket.submit", title="too broad", scope=["server/**"], **args), "scope_creep"
        )
        first = f("ticket.submit", title="storage", scope=["app/model.py"], **args)
        self.assertIn("prd_coverage", f("explain", ticket=first["id"])["reasons"])
        second = f(
            "ticket.submit", title="enqueue", scope=["app/queue.py"], **dict(args, requirements=["queue"])
        )
        self.assertFalse(any(f("prd.coverage", id=prd["id"]).values()))
        dependent = f(
            "ticket.submit", title="after storage", scope=["app/after"], dependencies=[first["id"]], **args
        )
        lease = f("foreman", assign=first["id"], expected=first["rev"])
        self.assertIn("conflict:" + first["id"], f("explain", ticket=second["id"])["reasons"])
        self.assertIn(first["id"] + ":not integrated", f("explain", ticket=dependent["id"])["reasons"])
        f("ticket.cancel", ticket=first["id"], expected=first["rev"] + 1, reason="rejected")
        self.assertIn(first["id"] + ":declined dependency", f("explain", ticket=dependent["id"])["reasons"])
        self.assertEqual(f.fail("git.prepare", ticket=first["id"], attempt=lease["id"]), "stale_attempt")

    def test_signal_gates(self):
        f = self.f
        f("project.create", id="site")
        t = f(
            "ticket.submit",
            title="label",
            project="site",
            scope=["app/**"],
            acceptance=["correct"],
            authorized=True,
            edits=["copy.patch"],
        )
        result = f("run", ticket=t["id"], until="commit")
        cand = f("record", kind="candidate", id=result["candidate"])

        def signal(when, state, **kw):
            return f(
                "signals.local",
                id=str(when),
                project="site",
                at=when,
                payload=dict(
                    dict(subject="assertion", state=state, candidate=cand["id"], commit=cand["pins"]["app"]),
                    **kw,
                ),
            )

        self.assertEqual(signal(5, "failure")["ticket"], t["id"])
        self.assertTrue(f("status", ticket=t["id"])["signal_hold"])
        self.assertEqual(signal(4, "success")["disposition"], "stale")
        self.assertEqual(signal(6, "success", commit="old")["disposition"], "superseded")
        signal(7, "success")
        self.assertFalse(f("status", ticket=t["id"])["signal_hold"])
        self.assertNotEqual(signal(8, "failure", fault="flake")["ticket"], t["id"])
        f("project.policy", project="site", expected=1, policy={"product": True, "required": ["new"]})
        self.assertEqual(f.fail("check.run", candidate=cand["id"]), "stale_policy")

    def test_inventory(self):
        f = self.f
        ui, api, shared = [self.base / key for key in ("front", "back", "shared")]
        repo(ui, {
            "home.html": "<h1>hello</h1>",
            "package.json": '{"scripts":{"postinstall":"touch EXECUTED"}}',
        })
        (ui / "home.html").write_text("draft")
        (ui / "scratch").write_text("untracked")
        def snapshot():
            return {p.relative_to(ui): p.read_bytes() for p in ui.rglob("*") if p.is_file()}
        before = snapshot()
        inventory = f("project.adopt", id="site", repos=dict(ui=str(ui), api=str(api), shared=str(shared)))
        self.assertEqual(set(inventory["gaps"]), {"api", "shared"})
        task = f("ticket.submit", project="site", title="wording", authorized=True,
                 scope=["ui/home.html"], acceptance=["copy"])
        self.assertIn("incomplete_inventory", f("explain", ticket=task["id"])["reasons"])
        repo(api, {"rules.py":"def eligible(): return True"})
        self.assertEqual(f.fail("project.refresh", project="site", expected=1), "source_unavailable")
        repo(shared, {"schema.sql": "CREATE TABLE item(id INT);"})
        idx = f("project.refresh", project="site", expected=1)
        self.assertEqual(len(idx["sources"]), 3)
        self.assertIn("ui/home.html", idx["verify_version_ui"])
        self.assertEqual(f("ontology.index", project="site")["blob"], idx["blob"])
        self.assertTrue(f("explain", ticket=task["id"])["eligible"])
        f("project.adopt", id="another", repos={"shared": str(shared)})
        self.assertEqual(before, snapshot())
