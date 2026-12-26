"""Real local verification without a synthetic change or promotion."""
import tempfile
import unittest
from pathlib import Path

from helper import Factory
from test_control import git, repo


class Baseline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.f = Factory(self.root / "authority")
        self.source = self.root / "src"
        repo(self.source, {"text.md": "expected\n", ".env.stage": "local only\n"})
        self.pin = git(self.source, "rev-parse", "HEAD")
        self.oid = git(self.source, "rev-parse", "HEAD:.env.stage")

    def adopt(self, *, scoped=False, **changes):
        program = ("from pathlib import Path\n"
                   "assert not Path('.env.stage').exists()\n"
                   "assert Path('text.md').read_text() == 'expected\\n'\n"
                   "print('content')\n")
        command = dict(id="content", cwd="src", cases=["content"], argv=["python3", "-Ic", program])
        if scoped:
            command["components"] = ["src"]
        policy = dict(checks=[command], required=["content"], omit_private={"src/.env.stage": self.oid})
        policy.update(changes)
        return self.f("project.adopt", id="site", repos={"src": str(self.source)}, policy=policy)

    def test_disposable_execution_is_separate_from_release_evidence(self):
        f = self.f
        settings = dict(settings={"providers": ["docker"]}, expected=0)
        registered = f("execution.configure", **settings, approve=f("execution.configure", **settings)["approve"])
        p = self.adopt(execution={"providers": ["docker"], "max_seconds": 30})
        baseline = f("check.baseline", project="site")
        self.assertTrue(baseline["passed"])
        self.assertEqual(baseline["tests"][0]["execution"]["provider"], "docker")
        f("release.request", id="FIRST", project="site", authorized=True, expected=p["rev"],
          pins={"src": self.pin})
        done = f("run", ticket="FIRST")
        self.assertEqual(done["state"], "completed", done)
        proof, = f("list", kind="proof")
        self.assertEqual(proof["tests"][0]["execution"]["provider"], "docker")
        releases = f("release.list", project="site")
        args = dict(candidate=proof["id"], argv=["python3", "-ISc",
                    "from pathlib import Path; p=Path('src/text.md'); print(p.read_text()); p.write_text('local')"])
        plan = f("execution.sandbox", **args)
        self.assertFalse(plan["executed"])
        self.assertEqual(f.fail("execution.sandbox", **dict(args, argv=["true"]),
                                approve=plan["approve"]), "approval_changed")
        self.assertEqual(f.fail("execution.sandbox", candidate=proof["id"], argv=["echo", "\0"]), "invalid_argv")
        for index in range(2):
            request = dict(op="execution.sandbox", args=dict(args, approve=plan["approve"]),
                           request=f"experiment-{index}")
            answer = f.rpc(request)
            self.assertTrue(answer["ok"], answer)
            self.assertEqual(f.rpc(request), answer)
            run = answer["result"]
            self.assertFalse(run["evidence_for_release"])
            self.assertIn("expected", run["output"])
            self.assertEqual(run["experiment"]["rc"], 0)
            self.assertTrue(run["experiment"]["receipt"]["clean"])
        self.assertEqual([proof], f("list", kind="proof"))
        self.assertEqual(releases, f("release.list", project="site"))
        environment = f("environment.prepare", candidate=proof["id"])
        self.addCleanup(f, "environment.stop", environment=environment["id"])
        changed = dict(settings={"providers": ["docker"]}, expected=registered["rev"])
        f("execution.configure", **changed, approve=f("execution.configure", **changed)["approve"])
        self.assertEqual(f.fail("execution.sandbox", **args, approve=plan["approve"]), "superseded")
        self.assertEqual(f.fail("environment.native", environment=environment["id"], generation=environment["generation"],
                                argv=["true"]), "proof_required")
        self.assertEqual(len(f("list", kind="execution_experiment")), 2)

    def imported(self, *, previous=False, failing=False):
        f = self.f
        p = self.adopt(scoped=previous)
        if previous:
            f("release.request", id="FIRST", project="site", authorized=True, expected=p["rev"],
              pins={"src": self.pin})
            self.assertEqual(f("run", ticket="FIRST")["state"], "completed")
        bare = self.root / "upstream.git"
        git(self.root, "clone", "-q", "--bare", "--no-local", str(self.source), str(bare))
        self.binding = dict(id="origin", project="site", repo="src", actions=["fetch"],
                            url=str(bare), zero_charge=True)
        f("git.connect", **self.binding)
        commits = []
        for i in range(2):
            (self.source / "extra").write_text(str(i) + "\n")
            if failing:
                (self.source / "text.md").write_text("invalid\n")
            git(self.source, "add", "extra")
            git(self.source, "commit", "-qam", "external")
            commits.append(git(self.source, "rev-parse", "HEAD"))
        git(self.source, "push", "-q", str(bare), "HEAD:main")
        f("git.fetch", id="origin", expected=1)
        self.ship = dict(id="COPY", project="site", authorized=True, expected=p["rev"],
                         pins={"src": commits[-1]})
        self.commits = commits
        return f("check.baseline", project="site")

    def test_reviewed_history_signed_source_and_previous_delivery(self):
        f = self.f
        baseline = self.imported(previous=True)
        before, = f("release.list", project="site")
        review = f("release.history", project="site", baseline=baseline["id"])
        self.assertEqual(review["previous"], before["id"])
        self.assertEqual(review["commits"]["src"], sorted(self.commits))
        self.assertEqual(review["from_pins"], {"src": self.pin})
        self.assertEqual(f("release.list", project="site"), [before])
        self.assertEqual(f.fail("release.request", **self.ship,
                                history=dict(review["history"], approve="0"*64)), "history_changed")
        self.assertEqual(f.fail("release.request", **dict(self.ship, authorized=False),
                                history=review["history"]), "denied")
        ticket = f("release.request", **self.ship, history=review["history"])
        self.assertEqual(f.fail("ticket.revise", ticket=ticket["id"], expected=ticket["rev"],
                                changes={"history": {}}), "protected")
        done = f("run", ticket=ticket["id"])
        self.assertEqual(done["state"], "completed", done)
        release = f("record", kind="release", id=done["release"])
        m = release["manifest"]
        self.assertEqual(m["pins"], self.ship["pins"])
        self.assertEqual(m["previous"], before["id"])
        self.assertFalse(m["changes"])
        self.assertEqual(m["reconciliation"]["archive"], review)
        self.assertEqual(f("release.readback", release=release["id"]), release["receipt"])
        self.assertEqual(f("record", kind="release", id=before["id"])["signature"], before["signature"])
        self.assertFalse(f("record", kind="verification", id=m["run"])["cached"])
        self.assertEqual(f.fail("release.request", **dict(self.ship, id="REPEAT"),
                                history=review["history"]), "history_changed")

        # The same component bytes have a valid prior receipt. Approval still requires a new check.
        git(self.source, "commit", "-q", "--allow-empty", "-m", "external metadata")
        git(self.source, "push", "-q", self.binding["url"], "HEAD:main")
        f("git.fetch", id="origin", expected=1)
        later = f("check.baseline", project="site")
        again = f("release.history", project="site", baseline=later["id"])
        f("release.request", **dict(self.ship, id="NEXT", pins=later["pins"]), history=again["history"])
        next_release = f("record", kind="release", id=f("run", ticket="NEXT")["release"])
        check, = f("record", kind="verification", id=next_release["manifest"]["run"])["tests"]
        prior, = f("record", kind="verification", id=m["run"])["tests"]
        self.assertEqual(check["input"], prior["input"])
        self.assertFalse(check["cached"])

    def test_observed_history_rechecks_the_remote(self):
        f = self.f
        baseline = self.imported()
        review = f("release.history", project="site", baseline=baseline["id"])
        t = f("release.request", **self.ship, history=review["history"])
        git(self.source, "commit", "-q", "--allow-empty", "-m", "advance")
        git(self.source, "push", "-q", self.binding["url"], "HEAD:main")
        self.assertEqual(f.fail("release.request", **dict(self.ship, id="LATE"),
                                history=review["history"]), "stale_base")
        self.assertEqual(f.fail("run", ticket=t["id"]), "stale_base")
        self.assertFalse(f("release.list", project="site"))

    def test_failed_measurement_cannot_adopt_history(self):
        baseline = self.imported(failing=True)
        self.assertFalse(baseline["passed"])
        self.assertEqual(self.f.fail("release.history", project="site", baseline=baseline["id"]),
                         "upstream_baseline")

    def prepare(self):
        t = self.f("ticket.submit", project="site", title="Revise text", scope=["src/**"],
                   id="EDIT-41", authorized=True, acceptance=["Revised"],
                   verification={"Revised": ["content"]})
        self.args = dict(ticket=t["id"], attempt=self.f("claim", ticket=t["id"])["id"])
        return Path(self.f("git.prepare", **self.args)["paths"]["src"])

    def test_pinned_local_checks_do_not_authorize_delivery(self):
        self.adopt(check_memory_mib=640, check_scratch_mib=240, source_mib=2)
        (self.source / "text.md").write_text("unstaged")
        result = self.f("check.baseline", project="site")
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["pins"], {"src": self.pin})
        self.assertEqual(result["omitted"], ["src/.env.stage"])
        self.assertEqual(result["tests"][0]["passed_cases"], ["content"])
        for kind in ("ticket", "candidate", "proof", "deployment"):
            self.assertEqual(self.f("list", kind=kind), [])
        mission = self.f("mission.status", project="site")
        self.assertIn("delivery_unproven", [x["reason"] for m in mission["missions"] for x in m["checks"]])
        path = self.prepare()
        self.assertFalse((path / ".env.stage").exists())
        self.assertEqual(git(path, "status", "--porcelain"), "")
        self.assertEqual(self.f("check.edit", attempt=self.args["attempt"], stage="staged")["findings"], [])
        (path / "text.md").write_text("regression\n")
        cid = self.f("git.commit", **self.args)["id"]
        run = self.f("check.run", candidate=cid)
        self.assertFalse(run["passed"])
        self.assertEqual(run["tests"][0]["state"], "failed")
        self.assertTrue((self.source / ".env.stage").exists())

    def test_reviewed_render_input_is_still_verified_and_bound_to_its_tree(self):
        directory = self.source / "frames"
        directory.mkdir()
        (directory / "index.html").write_text("<canvas></canvas>")
        (directory / "render.js").write_text("export const width = 640")
        git(self.source, "add", "frames")
        git(self.source, "commit", "-m", "Add private video input")
        tree = git(self.source, "rev-parse", "HEAD:frames")
        key = "src/frames/index.html"
        reason = "Offscreen renderer for a video. No client loads this page."
        self.adopt(non_client_entries={key: dict(tree=tree, reason=reason)})
        baseline = self.f("check.baseline", project="site")
        self.assertTrue(baseline["passed"])
        self.assertIn(["src", "frames/index.html", tree, reason], baseline["controls"])
        work = self.prepare()
        self.assertTrue((work / "frames/index.html").exists())
        (work / "frames/render.js").write_text("export const width = 900")
        cid = self.f("git.commit", **self.args)["id"]
        result = self.f("check.run", candidate=cid)
        self.assertEqual(result["reason"], "control_conflict")
        self.assertEqual(result["plan"]["version_clients"], [key])
        self.assertIn("changed non-client entry " + key, result["plan"]["conflicts"])

    def test_client_registration_and_missing_inputs_cannot_be_exempted(self):
        directory = self.source / "frames"
        directory.mkdir()
        (directory / "index.html").write_text("<canvas></canvas>")
        git(self.source, "add", "frames")
        git(self.source, "commit", "-m", "Track a client")
        tree = git(self.source, "rev-parse", "HEAD:frames")
        key = "src/frames/index.html"
        rule = dict(tree=tree, reason="Reviewed renderer")
        self.adopt(client_entries=[key], non_client_entries={key: rule, "src/gone/index.html": rule})
        self.assertEqual(self.f.fail("check.baseline", project="site"), "control_conflict")
        work = self.prepare()
        (work / "text.md").write_text("Changed")
        cid = self.f("git.commit", **self.args)["id"]
        plan = self.f("check.run", candidate=cid)["plan"]
        self.assertEqual(plan["version_clients"], [key])
        self.assertIn("missing non-client entry src/gone/index.html", plan["conflicts"])
        self.assertIn("missing rendered version/history verifier for src", plan["conflicts"])

    def test_default_scan_does_not_hide_private_files(self):
        self.adopt(omit_private={})
        result = self.f("check.baseline", project="site")
        self.assertFalse(result["passed"])
        self.assertEqual(result["tests"], [])
        self.assertIn("src/.env.stage", [v["path"] for v in result["findings"]])

    def test_checkout_charges_only_pinned_visible_paths_and_still_limits_edits(self):
        # Identical blobs at two paths must not confer an exemption by object ID.
        raw = "X" * 8192
        for name in (".env.stage", "visible"):
            (self.source / name).write_text(raw)
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "shared blob")
        self.oid = git(self.source, "rev-parse", "HEAD:.env.stage")
        self.adopt()

        def submit(ticket, limit):
            self.f("ticket.submit", id=ticket, project="site", title=ticket, authorized=True,
                   scope=["src/**"], acceptance=["Revised"], verification={"Revised": ["content"]},
                   budget={"storage": limit})

        submit("SMALL", len(raw))
        self.assertEqual(self.f.fail("claim", ticket="SMALL"), "storage_budget")
        self.assertFalse(self.f("workspace.list", ticket="SMALL"))
        submit("FIT", len(raw) + 4096)
        args = dict(ticket="FIT", attempt=self.f("claim", ticket="FIT")["id"])
        work = Path(self.f("git.prepare", **args)["paths"]["src"])
        self.assertFalse((work / ".env.stage").exists())
        self.assertEqual((work / "visible").read_text(), raw)
        (work / "visible").write_text(raw * 2)
        self.assertEqual(self.f.fail("git.commit", **args), "storage_budget")
        self.assertFalse(self.f("list", kind="candidate"))

    def test_private_pins_are_exact_and_cannot_hide_code(self):
        p = self.adopt(omit_private={"src/.env.stage": "0" * 40})
        self.assertEqual(self.f.fail("check.baseline", project="site"), "private_input_changed")
        self.f("ticket.submit", id="STALE", project="site", title="Stale input", authorized=True,
               scope=["src/**"], acceptance=["Revised"], verification={"Revised": ["content"]})
        self.assertEqual(self.f.fail("claim", ticket="STALE"), "private_input_changed")
        self.assertFalse(self.f("workspace.list", ticket="STALE"))
        policy = dict(p["policy"], omit_private={"src/text.md": git(self.source, "rev-parse", "HEAD:text.md")})
        self.f("project.policy", project="site", expected=p["rev"], policy=policy)
        self.assertEqual(self.f.fail("check.baseline", project="site"), "invalid_private_inputs")

    def test_no_credit_for_exit_status_or_missing_executor(self):
        p = self.adopt(checks=[dict(id="content", argv=["true"], cases=["content"])])
        result = self.f("check.baseline", project="site")
        self.assertFalse(result["passed"])
        self.assertEqual(result["tests"][0]["state"], "inconclusive")
        self.f("project.policy", project="site", expected=p["rev"], policy=dict(p["policy"], checks=[]))
        self.assertEqual(self.f.fail("check.baseline", project="site"), "control_conflict")

    def test_resource_limits_are_bounded(self):
        p = self.adopt()
        for change in (dict(source_mib=True), dict(source_mib=513), dict(check_memory_mib=3073),
                       dict(check_scratch_mib=513), dict(check_memory_mib="512m"),
                       dict(check_scratch_exec="false"), dict(check_memory_mib=5, check_scratch_mib=2)):
            policy = dict(p["policy"], **change)
            p = self.f("project.policy", project="site", expected=p["rev"], policy=policy)
            self.assertEqual(self.f.fail("check.baseline", project="site"), "invalid_resource_limit")

    def test_source_budget_with_binary_input(self):
        # One byte over the smaller project limit. Include a NUL and batch delimiter.
        (self.source / "raw.bin").write_bytes(b"\x00\n" * (1 << 19) + b"x")
        git(self.source, "add", "raw.bin")
        git(self.source, "commit", "-m", "Add binary")
        p = self.adopt(source_mib=1, omit_private={})
        self.assertEqual(self.f.fail("check.baseline", project="site"), "source_budget")
        self.f("project.policy", project="site", expected=p["rev"], policy=dict(p["policy"], source_mib=2))
        report = self.f("check.baseline", project="site")
        self.assertEqual(report["bytes"], (1 << 20) + 1 + len(b"expected\nlocal only\n"))
        self.assertEqual(report["files"], 3)
        self.assertEqual(report["tests"], [])
        self.assertEqual(report["findings"][0]["path"], "src/.env.stage")

    def test_executable_scratch_is_opt_in(self):
        script = ("from pathlib import Path\n"
                  "import subprocess\n"
                  "tool = Path('/tmp/test-tool')\n"
                  "tool.write_bytes(Path('/bin/true').read_bytes())\n"
                  "tool.chmod(0o700)\n"
                  "assert subprocess.run([tool]).returncode == 0\n"
                  "print('content')\n")
        p = self.adopt(checks=[dict(id="content", cases=["content"], argv=["python3", "-Ic", script])])
        self.assertFalse(self.f("check.baseline", project="site")["passed"])
        self.f("project.policy", project="site", expected=p["rev"], policy=dict(p["policy"], check_scratch_exec=True))
        self.assertTrue(self.f("check.baseline", project="site")["passed"])


class UpstreamBase(unittest.TestCase):
    def test_protected_merge_needs_independent_exact_base_and_specific_approval(self):
        from unittest.mock import patch
        from test_github_actions import Error, GitHubActions
        from test_upstream_review import UpstreamReview
        import publication

        host, upstream = GitHubActions(), UpstreamReview()
        for env in (host, upstream):
            self.addCleanup(env.doCleanups)
            env.setUp()
        c = host.c
        program = ("from pathlib import Path\n"
                   "assert Path('news.md').read_text().strip() == 'upstream'\n"
                   "print('news')\n")
        check = dict(id="news", cwd="web", cases=["news"], argv=["python3", "-Ic", program])
        c.call("project.adopt", dict(upstream.adoption, policy=dict(checks=[check], required=["news"])))
        remote = c.put("git_remote", "website", dict(upstream.binding, github_app="website", enabled=True,
                                                   url="https://github.com/team/web.git"))
        invoke = publication.invoke

        def local(context, binding, *args):
            rewritten = [str(upstream.remote) if arg == remote["url"] else arg for arg in args]
            return invoke(context, upstream.binding, *rewritten)

        self.enterContext(patch.object(publication, "invoke", local))
        # A failing prior baseline and a fresh authenticated one on the same project.
        old = c.call("check.baseline", dict(project="shop"))
        self.assertFalse(old["passed"])
        tip = host.pr["base"]["sha"] = host.branch["commit"]["sha"] = upstream.advance()
        c.call("git.fetch", dict(id="website", expected=1))
        before = c.call("check.baseline", dict(project="shop"))
        self.assertTrue(before["passed"])
        cid = upstream.candidate(lambda op, **kw: c.call(op, kw))
        proof = c.call("check.run", dict(candidate=cid))
        self.assertTrue(proof["passed"] and proof["plan"]["review_only"])
        slot = c.need("attempt", c.need("candidate", cid)["attempt"])
        integrated = c.call("run", {"ticket": "BUG", "until": "verify", "continue": slot["fence"]})
        self.assertEqual(integrated["state"], "integrating")
        effect = c.call("git.publish", dict(id="website", expected=1, candidate=cid))
        host.head = host.pr["head"]["sha"] = host.runs[0]["head_sha"] = effect["receipt"]
        with self.assertRaises(Error) as exc:
            host.invoke("merge")
        self.assertEqual(exc.exception.code, "untracked_commit")
        with self.assertRaisesRegex(Error, "upstream_baseline"):
            host.invoke("merge", baseline=old["id"])
        for invalid in (None, "", "a" * 32):
            with self.assertRaisesRegex(Error, "upstream_baseline"):
                host.invoke("merge", baseline=invalid)
        for mismatch in (dict(policy="0"*64), dict(inputs="0"*64), dict(observations={}),
                         dict(tests=[]), dict(passed=False), dict(verifier="other")):
            invalid = c.put("check_baseline", "b"*32, dict(before, **mismatch))
            with self.assertRaisesRegex(Error, "upstream_baseline"):
                host.invoke("merge", baseline=invalid["id"])
        approval = host.invoke("merge", baseline=before["id"])
        anchor = approval["action"]["upstream"]
        self.assertEqual(anchor["baseline"], before["id"])
        self.assertEqual(anchor["pins"], {"web": tip})
        self.assertEqual(anchor["history"]["web"]["commits"], 1)
        self.assertFalse(host.writes)
        with self.assertRaises(Error) as exc:
            c.call("git.land", dict(candidate=cid))
        self.assertEqual(exc.exception.code, "untracked_commit")
        with self.assertRaises(Error) as exc:
            c.call("release.run", dict(candidate=cid))
        self.assertEqual(exc.exception.code, "untracked_commit")
        approval_args = dict(baseline=before["id"], approve=approval["plan_sha256"])
        host.runs[0]["id"] += 1
        with self.assertRaisesRegex(Error, "github_approval"):
            host.invoke("merge", **approval_args)
        host.runs[0]["id"] -= 1
        self.assertFalse(host.writes)
        host.lose = True
        with self.assertRaisesRegex(Error, "transport_lost"):
            host.invoke("merge", **approval_args)
        host.lose = False
        row = host.invoke("merge", **approval_args)
        self.assertEqual(row["state"], "confirmed")
        self.assertEqual(row["upstream"], anchor)
        self.assertEqual(len(host.writes), 1)
        self.assertFalse(c.all("release") or c.all("deployment"))
        self.assertEqual(host.invoke("merge", **approval_args), row)
        self.assertEqual(len(host.writes), 1)
        # External completion requires an independent production receipt for the exact merged commit.
        from core import now
        t = c.need("ticket", "BUG")
        self.assertEqual((t["state"], t["attempt"], t["external_merge"]), ("observing", None, row["id"]))
        self.assertNotIn("release", {k for k, v in t.items() if v})
        self.assertEqual(c.need("attempt", slot["id"])["state"], "observing")
        merged = row["receipt"]["commit"]
        measurement = dict(project="shop", service="site", deployment=merged, environment="production",
                           committed=now()-2, deployed=now(), failed=False, rework=False, proof="e"*64)
        args = dict(merge=row["id"], service="site", proof=measurement["proof"])
        c.call("metrics.deployment", dict(measurement, deployment=host.head))
        with self.assertRaisesRegex(Error, "delivery_evidence"):
            host.invoke("delivery", **args)
        incident = dict(measurement, service="other", failed=True, incident=measurement["deployed"])
        c.call("metrics.deployment", incident)
        with self.assertRaisesRegex(Error, "delivery_evidence"):
            host.invoke("delivery", **dict(args, service="other"))
        c.call("metrics.deployment", measurement)
        with self.assertRaisesRegex(Error, "delivery_evidence"):
            host.invoke("delivery", **dict(args, proof="a"*64))
        self.assertEqual(c.need("ticket", "BUG")["state"], "observing")
        delivery = host.invoke("delivery", **args)
        self.assertEqual(delivery["commit"], merged)
        self.assertEqual(c.need("ticket", "BUG")["state"], "completed")
        self.assertEqual(host.invoke("delivery", **args), delivery)
        self.assertFalse(c.all("release") or c.all("deployment"))
        self.assertEqual(len(host.writes), 1)
