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
    # Detached maintenance would change .git while a test compares it.
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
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


def self_checkout(base, source):
    """Work on the supplied commit, even when the source is a topic branch or tag."""
    tip = git(source, "rev-parse", "--verify", "HEAD^{commit}")
    clone = base / "clone"
    git(base, "clone", "-q", "--no-local", "--", str(source), str(clone))
    # Project adoption expects main. Set that branch only in this disposable clone.
    git(clone, "checkout", "-q", "-B", "main", tip)
    return clone


def patch(filename, old, new):
    return "".join(
        difflib.unified_diff(old.splitlines(True), new.splitlines(True), "a/" + filename, "b/" + filename)
    )


def stage_index_files(path, files):
    """Use raw Git path bytes, independent of what the host filesystem can store."""
    data = bytearray()
    for name, content in files.items():
        oid = subprocess.check_output(["git", "-C", path, "hash-object", "-w", "--stdin"], input=content)
        data.extend(b"100644 " + oid.strip() + b"\t" + name + b"\0")
    subprocess.run(["git", "-C", path, "update-index", "--add", "-z", "--index-info"], input=data, check=True)


def commit_index_files(path, files):
    stage_index_files(path, files)
    git(path, "commit", "-qm", "add index entries")
    return git(path, "rev-parse", "HEAD")


def repo(path, files):
    path.mkdir()
    git(path, "init", "-b", "main")
    for name, text in files.items():
        (path / name).write_text(text)
    git(path, "add", ".")
    git(path, "commit", "-m", "baseline")


# This deterministic external worker sees two fresh copies of the fixture and
# the brief. It has no decision history, control database or prepared diffs.
NOTICE_WORKER = r"""import json,os,pathlib,re,sys
task=json.load(sys.stdin)
assert "patches" not in task and "MW_HOME" not in os.environ
decision,=task["intent"]
assert decision["id"]=="notice" and decision["scope"]=="residential"
assert task["pins"]=={"notice":decision["rev"]}
answer=decision["answer"]
hours=answer["hours"]
assert type(hours) is int and hours>0
assert type(answer["existing"]) is bool and type(answer["inclusive"]) is bool
operator=">=" if answer["inclusive"] else ">"
expression=f"seconds {operator} {hours} * 3600"
for name in task["bases"]:
    assert name+"/rule.py" in task["work"]["scope"]
    assert not pathlib.Path(name,".git").exists()
    rule=pathlib.Path(name,"rule.py")
    source=rule.read_text()
    pattern=r"seconds (?:>=|>) [0-9]+ [*] 3600"
    if not answer["existing"]:
        prior=re.search(pattern,source).group()
        expression_for_repo=f"({prior} if existing else {expression})"
    else:
        expression_for_repo=expression
    changed,n=re.subn(pattern,expression_for_repo,source)
    assert n==1
    rule.write_text(changed)
print(json.dumps(dict(outcome="edited",session=task["request"],model="local",usage=dict(input=0,output=0))))
"""

# The verifier is a separate protected program. It receives values from
# governing decisions at execution time rather than inspecting worker output.
BOUNDARY = """import sys,json,datetime
from api.rule import eligible
from web.rule import eligible as displayed
from api.service import cancel
from web.portal import can_cancel
hours=int(sys.argv[1])
inclusive=json.loads(sys.argv[2])
existing=json.loads(sys.argv[3])
assert existing and inclusive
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
# Compare actual instants. Exercise the visible option and the final mutation.
clock=int(then.timestamp())
for old in [False, True]:
    for delta in [-1,0,1]:
        visit=dict(start=clock+hours*3600+delta, existing=old, kind="routine")
        assert can_cancel(visit,clock)==(delta>=0)
        assert cancel(visit,clock)==(delta>=0)
        assert bool(visit.get("cancelled"))==(delta>=0)
    for changed in ["clock", "reschedule"]:
        visit=dict(start=clock+hours*3600, existing=old, kind="routine")
        assert can_cancel(visit,clock)
        if changed=="reschedule":
            visit["start"]-=1
        now=clock+int(changed=="clock")
        assert not cancel(visit,now) and not visit.get("cancelled")
        assert not can_cancel(visit,now)
assert displayed(30*3600,True,"routine")==eligible(30*3600,True,"routine")== (hours<=30)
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
        from test_runtime import IMAGE
        import json

        fixture = Routes()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f = fixture.f
        fixture.route("slack", ["chat", "notify"])
        fixture.route("teams", ["chat"])
        old = {"api": 12, "web": 48}
        adapters = {
            "api": {"service.py": """from .rule import eligible
def cancel(visit,now):
    if not eligible(visit["start"]-now,visit["existing"],visit["kind"]):
        return False
    visit["cancelled"]=True
    return True
""",
                    "test_helper.py": """def reminder_due(seconds):
    return seconds <= 24 * 3600
assert reminder_due(24 * 3600)
assert not reminder_due(24 * 3600 + 1)
"""},
            "web": {"portal.py": """from .rule import eligible
def can_cancel(visit,now):
    return eligible(visit["start"]-now,visit["existing"],visit["kind"])
"""},
        }
        for name, h in old.items():
            root = self.base / name
            repo(
                root,
                {
                    "rule.py": rule(h),
                    "README.md": "Helper assumes 24 hours.\n",
                    "install.sh": "touch NEVER_EXECUTE\n",
                    **adapters[name],
                },
            )
            (root / "README.md").write_text("dirty\n")
        args = dict(
            id="calendar",
            repos={k: str(self.base / k) for k in old},
            policy=dict(
                intent=dict(notice=dict(
                    scope="residential",
                    audience=["director"],
                    fields=dict(
                        hours=dict(type="integer", label="Elapsed hours of notice for routine visits",
                                   sources=[dict(repo=name, path="rule.py", before="seconds >= ", after=" * 3600")
                                            for name in old] + [
                                       dict(repo="api", path="README.md", before="Helper assumes ", after=" hours.")
                                   ]),
                        inclusive=dict(type="boolean", label="Does exactly the cutoff qualify?"),
                        existing=dict(type="boolean", label="Does this include existing bookings?"),
                    ),
                )),
                checks=[
                    dict(
                        id="intent", applies_to=["api/**", "web/*.py"],
                        argv=[
                            "python3",
                            "-c",
                            BOUNDARY,
                            dict(decision="notice", field="hours"),
                            dict(decision="notice", field="inclusive"),
                            dict(decision="notice", field="existing"),
                        ],
                        cases=["boundary suite passed"],
                    )
                ]
            ),
        )
        project = f("project.adopt", **args)
        f("profile.put", id="policy-worker", provider="external", model="local", projects=["calendar"],
          image=IMAGE, argv=["python3","-ISc",NOTICE_WORKER], authorized=True, expires=int(time.time())+600)
        mirrors = project["mirrors"]
        bases = {name:git(root, "rev-parse", "main") for name,root in mirrors.items()}
        # Replay the adopted versions, including the unrelated passing helper,
        # off-network at a fixed instant. Never execute the dirty working copy.
        def replay(pins):
            fixture_files = {
                name+"/"+filename:git(mirrors[name], "show", pins[name]+":"+filename)
                for name in mirrors for filename in ["rule.py", *adapters[name]]
            }
            script = """import json,pathlib,sys
for name,text in json.load(sys.stdin).items():
    path=pathlib.Path(name)
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
sys.path.insert(0,"/tmp")
from api import test_helper
from api.service import cancel
from web.portal import can_cancel
clock=1772967600
visit=dict(start=clock+30*3600, existing=True, kind="routine")
print(json.dumps(dict(web=can_cancel(visit,clock),api=cancel(visit,clock))))
"""
            return json.loads(subprocess.check_output(
                ["docker","run","--rm","-i","--pull=never","--network=none","--read-only",
                 "--tmpfs=/tmp:size=16m,mode=1777","--user=65534:65534","--cap-drop=ALL",
                 "--security-opt=no-new-privileges","--pids-limit=32","--memory=128m","--cpus=1",
                 "-w","/tmp",IMAGE,"python3","-ISBc",script],
                input=json.dumps(fixture_files),text=True,timeout=30))
        before = replay(bases)
        self.assertEqual(before, dict(web=False,api=True))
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
        t = f(
            "ticket.submit",
            project="calendar",
            title="Align cancellation",
            rules=["notice"],
            acceptance=["use elapsed hours including exact threshold"],
            verification={"use elapsed hours including exact threshold": ["intent"]},
            scope=["api/rule.py", "web/rule.py"],
            authorized=True,
            profile="policy-worker",
        )
        second = f(
            "ticket.submit",
            project="calendar",
            title="reminder copy",
            scope=["web/**"],
            acceptance=["same policy"],
            verification={"same policy": ["intent"]},
            rules=["notice"],
        )
        logo = f(
            "ticket.submit",
            project="calendar",
            title="new logo",
            edits=[{"web":patch("logo.svg","","<svg><title>Calendar</title></svg>\n")}],
            authorized=True,
            scope=["web/logo.svg"],
            acceptance=["accessible"],
            verification={"accessible": {"path": "web/logo.svg", "contains": "<title>Calendar</title>"}},
        )
        inspect = dict(project="calendar",rule="notice")
        discovery = f("intent.inspect", **inspect)
        self.assertEqual({(o["repo"],o["path"],o["revision"],o["value"]) for o in discovery["observations"]},
                         {("api","rule.py",bases["api"],12), ("web","rule.py",bases["web"],48),
                          ("api","README.md",bases["api"],24)})
        self.assertEqual(set(discovery["tickets"]), {t["id"], second["id"]})
        self.assertEqual(discovery["conflicting"], ["hours"])
        self.assertEqual(discovery["known"], {})
        self.assertEqual(set(discovery["missing"]), {"hours", "inclusive", "existing"})
        q = discovery["question"]
        self.assertEqual(q["options"]["hours"], [12, 24, 48])
        self.assertEqual(f("intent.inspect", **inspect)["question"], q)
        self.assertEqual(set(q["fields"]), {"hours","inclusive","existing"})
        self.assertEqual(q["audience"], ["director"])
        self.assertEqual(q["scope"], "residential")
        self.assertEqual(len([x for x in f("list",kind="question") if x["state"]=="pending"]), 1)
        self.assertFalse(f("explain", ticket=second["id"])["eligible"])
        self.assertTrue(f("explain", ticket=logo["id"])["eligible"])
        self.assertFalse(f("explain", ticket=t["id"])["eligible"])
        # Eligibility alone does not establish progress. Require a real delivery
        # before answering, and preserve the dependent question across the advance.
        brand = f("run", ticket=logo["id"])
        self.assertEqual(brand["state"], "completed")
        brand_release = f("record", kind="release", id=brand["release"])
        self.assertEqual(brand_release["manifest"]["intent"], {})
        self.assertEqual(f("release.readback",release=brand["release"]),brand_release["receipt"])
        brand_heads = brand_release["manifest"]["pins"]
        self.assertEqual(git(mirrors["web"],"show",brand_heads["web"]+":logo.svg"),
                         "<svg><title>Calendar</title></svg>")
        artwork = f("record",kind="proof",id=brand["candidate"])
        self.assertEqual(artwork["plan"]["outside_scope"][0]["decisions"],["notice"])
        self.assertEqual(artwork["review"]["accepted"],["millwright.document"])
        refreshed = f("intent.reconcile", **inspect)["question"]
        self.assertEqual(refreshed["id"], q["id"])
        self.assertEqual(refreshed["options"], q["options"])
        q = refreshed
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
        notice = f("chat.notify", route="calendar-slack", question=q["id"])
        self.assertEqual(notice["state"], "delivered")
        self.assertEqual(notice, f("chat.notify", route="calendar-slack", question=q["id"]))
        self.assertEqual(len(fixture.requests), 1)
        self.assertIn(q["id"], fixture.requests[-1][2]["text"])
        reply = dict(
            op="answer",
            user="alice",
            channel="public",
            question=q["id"],
            expected=q["rev"],
            answer=dict(hours=24),
        )
        packet = fixture.signed("calendar-teams", reply, project="calendar")
        unauthorized = fixture.signed("calendar-teams", dict(reply, user="outsider"), project="calendar")
        self.assertEqual(f.fail("chat.receive", **unauthorized), "audience")
        response = f("chat.receive", **packet)
        self.assertEqual(f.fail("chat.receive", **packet), "replay")
        partial = f("intent.inspect", **inspect)
        boundary = partial["question"]
        self.assertEqual(response, dict(accepted=True, rule="notice", question=q["id"],
                                        revision=boundary["rev"], pending=boundary["fields"]))
        self.assertEqual(partial["known"], {"hours": 24})
        self.assertNotIn("Elapsed hours", boundary["question"])
        self.assertEqual(boundary["id"], q["id"])
        self.assertEqual(boundary["rev"], q["rev"] + 1)
        self.assertEqual(f.fail("chat.receive", **fixture.signed("calendar-teams", reply, project="calendar")),
                         "stale_revision")
        self.assertEqual(set(boundary["fields"]), {"inclusive","existing"})
        self.assertEqual(set(partial["missing"]), {"inclusive","existing"})
        self.assertFalse(f("explain", ticket=t["id"])["eligible"])
        self.assertFalse(f("list", kind="decision"))
        self.assertEqual(f("chat.notify", route="calendar-slack", question=boundary["id"])["state"], "delivered")
        self.assertEqual(len(fixture.requests), 2)
        self.assertIn(boundary["question"], fixture.requests[-1][2]["text"])
        clarified = dict(reply, question=boundary["id"], expected=boundary["rev"],
                         answer=dict(inclusive=True, existing=True))
        f("chat.receive", **fixture.signed("calendar-teams", clarified, project="calendar"))
        decision = f("record", kind="decision", id="notice")
        self.assertEqual(decision["rev"], 1)
        self.assertEqual(decision["actor"], "director")
        self.assertEqual(decision["source"], boundary["id"])
        self.assertIsNone(f("intent.inspect", **inspect)["question"])
        self.assertEqual(decision["answer"],dict(hours=24,inclusive=True,existing=True))
        self.assertEqual(f("context",ticket=second["id"])["intent"],[decision])
        self.assertTrue(f("explain", ticket=t["id"])["eligible"])
        stage = f("run", ticket=t["id"], until="verify")
        self.assertEqual(stage["state"], "integrating", stage)
        first = f("record",kind="candidate",id=stage["candidate"])
        allowed = replay(first["pins"])
        self.assertEqual(allowed,dict(web=True,api=True))
        self.assertEqual(first["bases"], brand_heads)
        # An unrelated knowledge edit must not invalidate the protected result.
        f("ontology.put",project="calendar",id="branding",meaning="Portal logo",
          scope="branding",source="design handbook")
        self.assertTrue(f("check.run",candidate=first["id"])["cached"])
        question2 = f("decision.ask", **inspect, scope="residential", audience=["director"],
                      tickets=discovery["tickets"], fields=["hours"],
                      question="Should the applicable window be 36 hours?",
                      options=[24,36],recommendation="retain 24 until corrected",evidence=[decision["id"]])
        # The original signature must not authorize a different question,
        # even if the old scalar answer is valid for its narrower field set.
        redirected = dict(reply, question=question2["id"], expected=question2["rev"])
        replayed = dict(packet, envelope=dict(packet["envelope"], payload=redirected))
        self.assertEqual(f.fail("chat.receive", **replayed), "signature")
        self.assertEqual(
            f.fail("chat.receive", **fixture.signed("calendar-teams", reply, project="calendar")), "decision_denied"
        )
        self.assertEqual(f("record", kind="decision", id="notice"), decision)
        f(
            "chat.receive",
            **fixture.signed(
                "calendar-teams",
                dict(reply, question=question2["id"], expected=question2["rev"], answer=dict(hours=36)),
                project="calendar",
            ),
        )
        # Deliberately dispatch no reassessment, tick or worker callback.
        self.assertEqual(f.fail("git.land", candidate=stage["candidate"]), "stale_intent")
        self.assertEqual(f.fail("release.run", candidate=stage["candidate"]), "stale_intent")
        f("recover")
        governing = f("context", ticket=t["id"])["intent"][0]
        self.assertEqual(governing["answer"],dict(hours=36,inclusive=True,existing=True))
        self.assertEqual(governing["supersedes"], 1)
        self.assertEqual(governing["source"], question2["id"])
        self.assertEqual(governing["actor"], "director")
        self.assertEqual(f("context",ticket=second["id"])["intent"],[governing])
        stale = f("status", ticket=t["id"])
        self.assertTrue(stale.get("checkpoint"))
        self.assertEqual(stale["state"], "ready")
        self.assertTrue(f("explain", ticket=t["id"])["eligible"])
        fixed = f("run", ticket=t["id"])
        self.assertEqual(fixed["state"], "completed")
        self.assertEqual(
            f("record", kind="release", id=fixed["release"])["manifest"]["intent"], {"notice": 2}
        )
        prior = f("record", kind="proof", id=stage["candidate"])
        self.assertTrue(prior["passed"])
        self.assertEqual(prior["manifest"]["intent"], {"notice":1})
        release = f("record", kind="release", id=fixed["release"])
        corrected = replay(release["manifest"]["pins"])
        self.assertEqual(corrected,dict(web=False,api=False))
        self.assertEqual(f("release.readback",release=release["id"]),release["receipt"])
        self.assertEqual(len(f("release.list", project="calendar")), 2)
        after = f("intent.inspect", **inspect)
        self.assertEqual(after["known"], governing["answer"])
        self.assertEqual(after["missing"], [])
        self.assertIsNone(after["question"])
        self.assertEqual(after["options"]["hours"], [24, 36])
        self.assertEqual({o["repo"]: o["revision"] for o in after["observations"]},
                         release["manifest"]["pins"])
        self.assertEqual(len(f("list", kind="question")), 2)
        self.assertEqual(len(f("list", kind="decision")), 1)
        attempts = [a for a in f("list",kind="attempt") if a["ticket"]==t["id"]]
        self.assertEqual(len({a["container"] for a in attempts}),2)
        self.assertEqual({a["intent"]["notice"] for a in attempts},{1,2})
        for a in attempts:
            self.assertEqual(a["session"],a["id"])
            self.assertEqual(a["route"]["profile"],"policy-worker")
        for name in old:
            self.assertEqual(git(self.base/name,"rev-parse","HEAD"),bases[name])
            self.assertEqual((self.base/name/"README.md").read_text(),"dirty\n")
        print("J2 at 30 hours", before, "revision 1", allowed, "revision 2", corrected,
              "release",release["id"],"fresh workers",len(attempts),flush=True)
        self.assertEqual(git(mirrors["web"],"show","main:logo.svg"),"<svg><title>Calendar</title></svg>")
        more = f("ticket.submit",project="calendar",title="Footer copy",authorized=True,
                 scope=["web/credits.txt"],acceptance=["Include attribution"],
                 verification={"Include attribution": {"path": "web/credits.txt", "equals": "Design team\n"}},
                 edits=[{"web":patch("credits.txt","","Design team\n")}])
        self.assertEqual(f("run",ticket=more["id"])["state"],"completed")
        self.assertEqual(git(mirrors["web"],"show","main:credits.txt"),"Design team")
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
                verification={"counter remains readable": ["real"]},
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
            acceptance=["Counter remains readable without paid inference"],
            verification={"Counter remains readable without paid inference": ["real"]},
            budget={"cash": 0, "seconds": 900},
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
        args = dict(project="p", title="feature", scope=["app/**"], authorized=True,
                    acceptance=["Slot and checkout tests pass"],
                    verification={"Slot and checkout tests pass": ["product"]})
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
        clone = self_checkout(self.base, checkout)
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
            verification={"canonical length for numeric claims": ["measurement"]},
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
            verification={"persist": ["product"]},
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
            acceptance=["Heading uses appointment wording"],
            verification={"Heading uses appointment wording": {"path": "app/index.html",
                                                               "contains": "<h1>Home comfort appointment</h1>"}},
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
            "main": "File with the same name as the branch",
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
                 scope=["ui/home.html"], acceptance=["copy"],
                 verification={"copy": {"path": "ui/home.html", "contains": "<h1>Welcome</h1>"}})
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
