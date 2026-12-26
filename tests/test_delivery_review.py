"""Black-box product conformance under controlled, disposable data only."""

import tempfile
import unittest
from pathlib import Path

from helper import Factory
from test_control import repo


class ProductConformance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.f = Factory(self.root / "home")

    def setup_checkout(self, exclude=True):
        # Neither per-component test knows the other component's semantics.
        api, web = self.root / "service", self.root / "store"
        repo(api, {"pricing.py": "def total(items):\n    return 0\n"})
        repo(web, {"client.py": "def checkout(items):\n    return {}\n"})
        bindings = dict(
            requirements=["total", "checkout"], acceptance=["guest purchase"],
            exclusions=["no private data"] if exclude else [],
        )
        cases = [
            dict(id="returning", input=dict(member=True, items=[2,3]),
                 expect=dict(receipt=5), forbid=["address"], **bindings),
            dict(id="guest", input=dict(member=False, items=[1,3,7]),
                 expect=dict(receipt=11), forbid=["address"], **bindings),
        ]
        self.f("project.adopt", id="shop", repos=dict(service=str(api), store=str(web)),
               policy=dict(
                   checks=[dict(id="parts", argv=["python3", "-c",
                          "import service.pricing,store.client;assert callable(service.pricing.total);"
                          "assert callable(store.client.checkout);print('available')"], cases=["available"])],
                   prd_checks=dict(sales=dict(revision=1, journeys=[
                       dict(id="place-order", cases=cases, argv=["python3", "-m", "store.client"])
                   ]))))
        self.f("prd.put", id="sales", project="shop", scope=["service/**", "store/**"],
               problem="lost orders", success="paid visits", recovery="rollback",
               requirements=["total","checkout"], acceptance=["guest purchase"], exclusions=["no private data"])
        for key, claim in [("service", "total"), ("store", "checkout")]:
            self.f("ticket.submit", id=key, project="shop", title=claim, authorized=True,
                   scope=[key+"/**"], prd="sales", requirements=[claim], acceptance=["available"],
                   verification={"available": ["parts"]})

    def workspace(self, key):
        a = self.f("claim", ticket=key)
        args = dict(ticket=key, attempt=a["id"])
        return args, Path(self.f("git.prepare", **args)["paths"][key])

    def test_unregistered_exclusion(self):
        self.setup_checkout(exclude=False)
        self.assertEqual(self.f.fail("check.plan", ticket="service"), "unreviewed_prd")

    def test_product_counterexample_and_repair(self):
        self.setup_checkout()
        f = self.f
        a, root = self.workspace("service")
        (root / "pricing.py").write_text("def total(items):\n    return sum(items)\n")
        cid = f("git.commit", **a)["id"]
        proof = f("check.run", candidate=cid)
        self.assertTrue(proof["passed"], proof)
        self.assertEqual(proof["pending_prd"], {"sales":["checkout"]})
        self.assertEqual(f.fail("git.land", candidate=cid), "incomplete_prd")
        f("git.land", candidate=cid, defer_release=True)
        self.assertFalse(f("list", kind="verified"))
        a, root = self.workspace("store")
        program = """import json, sys
from service.pricing import total

def checkout(data):
    if not data["member"]:
        return {"error": "create account", "profile":{"address":"sensitive-marker"}}
    return {"receipt":total(data["items"])}

if __name__ == "__main__":
    print(json.dumps(checkout(json.load(sys.stdin))))
"""
        path = root / "client.py"
        path.write_text(program)
        cid = f("git.commit", **a)["id"]
        plan = f("check.plan", ticket="store")
        self.assertFalse(plan["prd_checks"]["sales"]["pending"])
        self.assertEqual(plan["prd_checks"]["sales"]["children"],
                         {"service":["total"],"store":["checkout"]})
        failed = f("check.run", candidate=cid)
        self.assertEqual(failed["tests"][0]["state"], "passed", failed)
        self.assertEqual(failed["reason"], "prd_conformance", failed)
        review = failed["prd_reviews"]["sales"]
        returning, guest = review["observations"]
        self.assertEqual(plan["environment"]["mode"], "automatic")
        self.assertNotEqual(returning["baseline"]["id"], guest["baseline"]["id"])
        self.assertEqual(returning["baseline"]["artifact"], review["artifact"])
        self.assertEqual(returning["state"], "passed")
        self.assertEqual(guest["mismatches"], ["receipt"])
        self.assertEqual(guest["forbidden"], ["address"])
        self.assertNotIn("sensitive-marker", str(review))
        self.assertEqual(review["demand"], "unmeasured")
        self.assertEqual(f.fail("git.land", candidate=cid), "proof_required")
        self.assertEqual(f("check.run", candidate=cid)["corrections"], failed["corrections"])
        linked = f("status", ticket=failed["corrections"][0])
        self.assertEqual(linked["parent"], "store")
        self.assertFalse(linked["authorized"])
        self.assertIn("place-order/guest", linked["instructions"])
        self.assertFalse(f("release.list", project="shop"))
        path.write_text(program.replace('if not data["member"]:', 'if not data["items"]:'))
        fixed = f("git.commit", **a)["id"]
        proof = f("check.run", candidate=fixed)
        self.assertTrue(proof["passed"], proof)
        self.assertTrue(proof["prd_reviews"]["sales"]["passed"])
        f("git.land", candidate=fixed)
        active = f("release.run", candidate=fixed)
        self.assertEqual(active["state"], "active")
        self.assertIn(proof["prd_reviews"]["sales"]["evidence"], active["manifest"]["evidence"])
        self.assertEqual(f("status", ticket=linked["id"])["state"], "superseded")
        counter = f("list", kind="counterexample")
        self.assertEqual(len(counter), 1)
        self.assertEqual(counter[0]["release"], active["id"])
        self.assertEqual(counter[0]["state"], "resolved")
        print("PRD", review["candidate"], [r["state"] for r in review["observations"]],
              guest["forbidden"], linked["id"], "->", active["id"])
