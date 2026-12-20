"""Real multi-repository compatibility, consumer and interrupted landing checks."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from helper import Factory
from test_control import git, repo


class Combination(unittest.TestCase):
    def test_three(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos = {}
            for name, data in dict(
                api="versions={1,2}\n", web="preferred=1\n", mobile="required=1\n"
            ).items():
                repo(root / name, {"schema.py": data})
                repos[name] = str(root / name)
            f = Factory(root / "home")
            contract = """from api.schema import versions
from web.schema import preferred
from mobile.schema import required
assert required in versions, "existing mobile is incompatible"
assert preferred in versions, "combined negotiation failed"
print("both consumers checked")
"""
            p = f(
                "project.adopt",
                id="platform",
                repos=repos,
                policy=dict(
                    landing_order=["api", "web"],
                    checks=[
                        dict(
                            id="combination",
                            argv=["python3", "-c", contract],
                            cases=["both consumers checked"],
                        )
                    ],
                ),
            )
            t = f(
                "ticket.submit",
                id="WIRE-8",
                project="platform",
                title="Protocol evolution",
                authorized=True,
                acceptance=["no regression"],
                verification={"no regression": ["combination"]},
                scope=["api/schema.py", "web/schema.py"],
            )
            slot = f("claim", ticket=t["id"])
            args = dict(ticket=t["id"], attempt=slot["id"])
            w = f("git.prepare", **args)
            api = Path(w["paths"]["api"]) / "schema.py"
            web = Path(w["paths"]["web"]) / "schema.py"

            def try_case(versions, prefer, expect):
                api.write_text("versions=" + versions + "\n")
                web.write_text("preferred=" + str(prefer) + "\n")
                candidate = f("git.commit", **args)
                proof = f("check.run", candidate=candidate["id"])
                self.assertEqual(proof["passed"], expect, proof.get("reason"))
                print(versions, prefer, proof["state"], candidate["id"], flush=True)
                return candidate

            old = try_case("{1,3}", 1, True)
            try_case("{1,2}", 2, True)
            try_case("{1,3}", 2, False)
            try_case("{2,3}", 2, False)
            good = try_case("{1,2,3}", 2, True)
            self.assertEqual(f.fail("git.land", candidate=old["id"]), "superseded")
            m = p["mirrors"]

            def read():
                return {k: git(v, "rev-parse", "main") for k, v in m.items()}

            with subprocess.Popen(
                ["git", "-C", m["web"], "update-ref", "--stdin"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as hold:
                try:
                    hold.stdin.write("start\nupdate refs/heads/main " + good["bases"]["web"] + "\nprepare\n")
                    hold.stdin.flush()
                    self.assertEqual(hold.stdout.readline().strip(), "start: ok")
                    self.assertEqual(hold.stdout.readline().strip(), "prepare: ok")
                    self.assertEqual(f.fail("git.land", candidate=good["id"]), "git_failed")
                    partial = read()
                    self.assertEqual(partial, dict(good["bases"], api=good["pins"]["api"]))
                    self.assertFalse(f("list", kind="verified"))
                    self.assertFalse(f("release.list", project="platform"))
                    print("Interrupted at", partial, flush=True)
                finally:
                    hold.stdin.write("abort\n")
                    hold.stdin.close()
                    hold.wait(timeout=5)
            f("git.land", candidate=good["id"])
            self.assertEqual(read(), good["pins"])
            self.assertEqual(f("record", kind="verified", id="platform")["pins"], good["pins"])
            self.assertEqual(f("release.run", candidate=good["id"])["manifest"]["pins"], read())
            self.assertEqual(read()["mobile"], good["bases"]["mobile"])
            print("Recovered", read(), flush=True)
