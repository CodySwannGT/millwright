"""Recheck intent at assignment and keep unrelated causes of a hold independent."""
import time
import unittest

from helper import Factory


class Authority(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.f("setup", slots=3)
        self.f("project.create", id="orchard")

    def ticket(self, title, scope="app/index.html", **kw):
        return self.f("ticket.submit", project="orchard", title=title, scope=[scope],
                      acceptance=["Visible hours"], verification={"Visible hours": ["browser"]},
                      authorized=True, **kw)

    def test_overlap(self):
        f = self.f
        first = self.ticket("Heading", "app/ind*.html")
        f("claim", ticket=first["id"])
        for pattern in ["app/*ex.html", "app/index.*", "app/ind[a-z]x.html", "index.html"]:
            other = self.ticket("Label", pattern)
            self.assertIn("conflict:" + first["id"], f("explain", ticket=other["id"])["reasons"])
            self.assertEqual(f.fail("claim", ticket=other["id"]), "ineligible")
        self.assertEqual(f("claim", ticket=self.ticket("Service", "app/*.py")["id"])["state"], "active")

    def test_narrow(self):
        f = self.f
        prd = dict(id="hours", project="orchard", problem="late", success="clearer",
                   requirements=["clock"], scope=["app/**"], acceptance=["Visible hours"], recovery="revert")
        p = f("prd.put", **prd)
        t = self.ticket("Hours", prd="hours", requirements=["clock"])
        self.assertEqual(f("context", ticket=t["id"])["knowledge"]["outcome"],
                         dict(id="hours", rev=p["rev"], problem="late", success="clearer",
                              requirements=["clock"], exclusions=[]))
        p = f("prd.put", **dict(prd, expected=p["rev"], scope=["app/*.py"]))
        self.assertIn("prd_revision", f("explain", ticket=t["id"])["reasons"])
        self.assertEqual(f.fail("claim", ticket=t["id"]), "ineligible")
        changes = dict(scope=["app/server.py"], authorized=True)
        update = dict(ticket=t["id"], expected=t["rev"], changes=changes)
        self.assertEqual(f.fail("ticket.revise", **update), "stale_prd")
        f("ticket.revise", **update, prd_revision=p["rev"])
        self.assertEqual(f("claim", ticket=t["id"])["intent"]["prd:hours"], p["rev"])

    def test_effective(self):
        f = self.f
        t = self.ticket("Hours", instructions="Eastern")
        self.assertNotEqual(t["id"], self.ticket("Hours", instructions="Pacific")["id"])
        ask = dict(project="orchard", tickets=[t["id"]], scope="office", rule="window", audience=["owner"],
                   fields=["hours"], question="Hours?", options=[12, 18], recommendation="12", evidence=["study"])
        old = f("decision.ask", **ask)
        q = f("decision.ask", **dict(ask, options=[24, 72], recommendation="24"))
        self.assertEqual(f.fail("decision.answer", question=old["id"], expected=old["rev"],
                                answer=dict(hours=12)), "stale_revision")
        d = f("decision.answer", question=q["id"], expected=q["rev"], answer=dict(hours=24))
        later = f("decision.revise", rule="window", expected=d["rev"], answer=dict(hours=72),
                  effective=int(time.time()) + 86400)
        ctx = f("context", ticket=t["id"])
        self.assertEqual(ctx["pins"], {"window": d["rev"]})
        self.assertEqual(ctx["intent"][0]["answer"], {"hours": 24})
        f("decision.revise", rule="window", expected=later["rev"], withdraw=True)
        self.assertEqual(f("context", ticket=t["id"])["intent"], [])
        self.assertEqual(f.fail("claim", ticket=t["id"]), "ineligible")

    def test_holds(self):
        f = self.f
        t = self.ticket("Label", "app/**", edits=["copy.patch"])
        candidate = f("run", ticket=t["id"], until="commit")["candidate"]
        commit = f("record", kind="candidate", id=candidate)["pins"]["app"]
        causes = ["assertion", "analysis", "runner"]
        for i, order in enumerate((causes, causes[::-1])):
            for j, fault in enumerate(causes + order):
                when = i * 10 + j + 1
                f("signals.local", project="orchard", id=str(when), at=when,
                  payload=dict(subject=fault, fault=fault, candidate=candidate, commit=commit,
                               state="success" if j >= 3 else "failure" if fault == "assertion" else "unavailable"))
                status = f("status", ticket=t["id"])
                self.assertEqual(status["signal_hold"], j != 5)
                self.assertEqual(len(status["blocking_signals"]), [1, 2, 3, 2, 1, 0][j])

    def test_rebuild_without_prior_checkout(self):
        import shutil
        import subprocess
        f = self.f
        term = dict(id="visit", project="orchard", scope="clinic", source="catalog",
                    meaning="appointment", aliases=["slot"])
        v = f("ontology.put", **term)
        f("ontology.put", **dict(term, expected=v["rev"], meaning="reserved appointment"))
        f("project.create", id="other")
        idx = f("record", kind="index", id="orchard")
        root = f.home / "intelligence"
        shutil.rmtree(root)
        (f.home / "artifacts" / idx["blob"]).unlink()
        restored = f("ontology.rebuild", project="orchard")
        self.assertEqual(restored["index"]["blob"], idx["blob"])
        self.assertTrue((root / "other/project/other.md").is_file())
        termfile = root / "orchard/term/visit.md"
        self.assertIn("reserved appointment", termfile.read_text())
        log = subprocess.check_output(["git", "-C", root, "log", "--format=%s", "--", termfile], text=True)
        self.assertEqual(len(log.splitlines()), 2)
        termfile.write_text("keep my draft")
        self.assertEqual(f("ontology.rebuild", project="orchard")["restored"], 0)
        self.assertEqual(termfile.read_text(), "keep my draft")
        self.assertEqual(f("ontology.search", project="orchard", query="slot")["facts"][0]["record"]["rev"], 2)
