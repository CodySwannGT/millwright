"""Installed CLI and real isolated checks on ordinary source, including a seeded regression."""
from pathlib import Path
import tempfile
import unittest

from helper import Factory
from test_control import patch, repo


class InstalledRollout(unittest.TestCase):
    def test_detect_and_restore_a_real_deferred_failure(self):
        f = Factory()
        self.addCleanup(f.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = Path(tmp.name) / "src"
        repo(src, {"text": "right\n", "load": "fast\n", "label": "zero\n"})

        def check(name, path, case, expected):
            code = f'v=open("{path}").read().strip();report_case("{case}",v=="{expected}")'
            return dict(id=name, argv=["python3", "-ISc", code], cases=[case], cwd="src")

        checks = [check("content", "text", "right", "right"), check("load", "load", "fast", "fast")]
        f("project.adopt", id="sample", repos={"src": str(src)},
          policy=dict(required=["millwright.progressive"], checks=checks))
        settings = dict(first_exposure_percent=3, placement={"load": dict(mode="post_deploy", severity="low")})
        args = dict(project="sample", expected=0, settings=settings)
        preview = f("assurance.configure", **args)
        f("assurance.configure", approve=preview["approve"], **args)

        def deploy(path, before, after, expected):
            edit = patch(path, before+"\n", after+"\n")
            t = f("ticket.submit", project="sample", title="Set " + path + " to " + after, scope=["src/**"],
                  acceptance=["Correct content"], verification={"Correct content": ["content"]},
                  edits=[{"src": edit}], authorized=True)
            result = f("run", ticket=t["id"])
            self.assertEqual(result["state"], expected, result.get("cause"))
            return result["release"]

        deploy("label", "zero", "one", "completed")
        good = deploy("label", "one", "two", "observing")
        signal = dict(release=good, samples=101, errors=0, healthy=True, p95=86, duplicates=0)
        self.assertEqual(f("release.observe", event="early", **signal)["exposure"], 3)
        checked = f("check.post_deploy", release=good)
        self.assertEqual(checked["state"], "passed")
        self.assertIn("fast", checked["runs"][0]["evidence"]["passed_cases"])
        self.assertEqual(f("release.observe", event="confirmed", **signal)["state"], "active")
        receipt = f("release.readback", release=good)
        bad = deploy("load", "fast", "slow", "observing")
        self.assertEqual(f("check.post_deploy", release=bad)["state"], "failed")
        releases = {r["id"]: r for r in f("release.list", project="sample")}
        self.assertEqual(releases[bad]["state"], "withdrawn")
        self.assertEqual(releases[good]["state"], "active")
        self.assertEqual(f("release.readback", release=good), receipt)
        self.assertEqual([e["release"] for e in f("list", kind="escape")], [bad])
