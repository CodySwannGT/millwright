"""Prospective predictions on the real verification path with the offline archive adapter."""
from unittest.mock import patch

import test_assurance as bed
import test_rollout as canary
from test_assurance import checks, core


def choices(mode="periodic", risk=0.05):
    return dict(content=dict(mode="blocking", risk=0.1, uncertainty=0.15, seconds=1.5),
                load=dict(mode=mode, risk=risk, uncertainty=0.2, seconds=3))


class Prospective(bed.Case):
    change = bed.Delivery.change
    deliver = bed.Delivery.deliver
    start = canary.Rollout.start
    post = canary.Rollout.post
    signal = canary.Rollout.signal

    def stage(self, **files):
        self.t, result = self.deliver(until="commit", **(files or {"banner": "new"}))
        self.assertEqual(result["state"], "verifying")
        self.cid = result["candidate"]
        return self.cid

    def plan_before(self):
        return self.c.call("check.predict", dict(candidate=self.cid))

    def seal(self, proposal=None, plan=None):
        return self.c.call("check.predict", dict(candidate=self.cid, choices=proposal or choices(),
                                                scope=(plan or self.plan_before())["scope"]))

    def finish(self):
        t = self.c.need("ticket", self.t["id"])
        x = self.c.need("attempt", t["attempt"])
        return self.c.call("run", {"ticket": t["id"], "continue": x["fence"]})

    def scores(self):
        return self.c.call("check.calibration", dict(project="p"))

    def test_vetoed_deferral_is_scored_against_the_first_failure(self):
        self.adopt()
        self.stage(load="slow")
        with patch.object(checks, "test_command", side_effect=AssertionError("prediction ran a check")):
            preview = self.plan_before()
            row = self.seal(plan=preview)
            self.assertEqual(row, self.seal(plan=preview))
        self.assertEqual(row["choices"]["load"]["mode"], "periodic")
        self.assertEqual(row["checks"]["load"]["allowed"], ["blocking"])
        self.assertEqual(row["effective"]["load"], "blocking")
        self.assertIsNone(self.c.get("proof", self.cid))
        self.assertEqual(self.scores()["summary"]["measured"], 0)
        self.assertEqual(self.finish()["state"], "repair")
        score = self.scores()
        self.assertEqual(score["mode"], "shadow")
        self.assertEqual(score["summary"]["proposed_misses"], 1)
        self.assertEqual(score["summary"]["eligible_misses"], 0)
        self.assertEqual(score["summary"]["escapes"], 0)
        self.assertEqual(score["summary"]["vetoed"], 1)
        self.assertEqual([v["measured"] for v in score["calibration"]], [1, 1])
        self.assertEqual(score["calibration"][0]["failure_rate"], 1.0)
        self.assertEqual(score["summary"]["measured"], 2)
        self.assertAlmostEqual(score["summary"]["brier"], (0.1**2 + 0.95**2)/2)
        with self.code("prediction_sealed"):
            self.seal(choices("blocking", 1), plan=preview)
        self.assertEqual(self.seal(plan=preview), row)
        self.assertEqual(self.c.all("release"), [])
        self.assertEqual(self.c.all("escape"), [])

    def test_known_results_close_the_window_even_for_a_new_candidate_id(self):
        self.adopt()
        self.stage()
        preview = self.plan_before()
        self.assertTrue(self.c.call("check.run", dict(candidate=self.cid))["passed"])
        with self.code("results_known"):
            self.seal(plan=preview)
        original = self.c.need("candidate", self.cid)
        self.cid = core.uid()
        self.c.put("candidate", self.cid, dict(original, pins={"src": "retitled"}))
        with self.code("results_known"):
            self.plan_before()
        self.assertEqual(self.scores()["summary"]["measured"], 0)

    def test_policy_changes_before_check_start_void_the_forecast(self):
        self.adopt()
        self.stage()
        preview = self.plan_before()
        self.configure()
        with self.code("prediction_changed"):
            self.seal(plan=preview)
        self.seal()
        self.configure(None)
        self.assertEqual(self.finish()["state"], "completed")
        score = self.scores()
        self.assertEqual(score["summary"]["measured"], 0)
        self.assertEqual(score["summary"]["superseded"], 2)

    def test_first_failed_trial_stays_failed_after_fresh_success(self):
        self.adopt()
        self.stage(load="slow")
        self.seal()
        first = self.c.call("check.run", dict(candidate=self.cid))
        self.assertFalse(first["passed"])
        def different_run(archive, policy, cmd, **kwargs):
            result = bed.container(archive, policy, cmd, **kwargs)
            return dict(result, state="passed", rc=0, missing=[], observed=1, passed_cases=cmd["cases"])
        with patch.object(checks, "test_command", side_effect=different_run):
            second = self.c.call("check.run", dict(candidate=self.cid, fresh=True))
        self.assertTrue(second["passed"])
        self.assertNotEqual(second["run"], first["run"])
        score = self.scores()
        self.assertEqual({x["run"] for x in score["checks"]}, {first["run"]})
        self.assertEqual((score["summary"]["failed"], score["summary"]["proposed_misses"]), (1, 1))

    def test_periodic_failure_uses_the_exact_release_and_tracks_the_real_escape(self):
        self.adopt()
        self.deliver(first="base")
        self.configure()
        self.stage(load="slow")
        sealed = self.seal(choices("periodic"))
        self.assertEqual(sealed["effective"]["load"], "periodic")
        release = self.finish()["release"]
        scores = self.scores()
        self.assertEqual(scores["summary"]["measured"], 1)
        self.assertEqual(scores["summary"]["unobserved"], 1)
        self.assertEqual(scores["summary"]["timed"], 0)
        self.assertIsNone(scores["summary"]["mean_absolute_seconds_error"])
        self.assertEqual(self.c.call("check.periodic", dict(project="p"))["results"][0]["outcome"], "escape")
        score = self.scores()
        item, = [x for x in score["checks"] if x["check"] == "load"]
        self.assertEqual((item["release"], item["state"]), (release, "failed"))
        self.assertEqual(item["escape"], self.c.all("escape")[0]["id"])
        self.assertEqual(score["tiers"]["standard"]["eligible_misses"], 1)
        self.assertEqual(score["coverage"], dict(attempted=2, predicted=1, project_escapes=1))
        self.assertEqual(score["summary"]["missed_escapes"], 1)
        self.assertEqual(score["summary"]["escapes"], 1)
        self.assertEqual(self.scores(), score)

    def test_post_deploy_recommendation_can_be_stricter_without_changing_live_checks(self):
        self.start()
        self.stage(load="slow")
        sealed = self.seal(choices("blocking", risk=0.95))
        self.assertEqual(sealed["checks"]["load"]["live"], "post_deploy")
        self.assertEqual(sealed["effective"]["load"], "blocking")
        r = self.c.need("release", self.finish()["release"])
        self.assertEqual(r["state"], "canary")
        self.assertEqual(self.scores()["summary"]["measured"], 1)
        self.assertEqual(self.post(r)["state"], "failed")
        result = self.scores()["summary"]
        self.assertEqual((result["failed"], result["proposed_misses"], result["escapes"]), (1, 0, 1))
        self.assertEqual((result["stricter_failures"], result["missed_escapes"]), (1, 0))
        self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")

    def test_newer_passing_release_does_not_supply_a_missing_observation(self):
        self.adopt()
        self.deliver(first="base")
        self.configure()
        self.stage()
        self.seal()
        self.finish()
        self.deliver(other="next")
        trace = bed.assurance.start(self.c, self.project(), "load", "h")
        current = bed.assurance.step(self.c, trace["id"], "h")
        self.assertEqual((current["state"], len(current["runs"])), ("running", 1))
        self.assertEqual(self.scores()["summary"]["unobserved"], 1)
        self.assertGreater(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        done = bed.assurance.complete(self.c, trace["id"], "h")
        self.assertEqual((done["outcome"], len(done["runs"])), ("passed", 2))
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        self.assertEqual(self.scores()["summary"]["unobserved"], 0)

    def test_periodic_check_finds_a_regression_already_repaired_in_production(self):
        self.adopt()
        _, base = self.deliver(first="base")
        self.configure()
        self.stage(load="slow")
        self.seal()
        regressed = self.finish()["release"]
        _, repaired = self.deliver(load="fast")
        trace, = self.c.call("check.periodic", dict(project="p"))["results"]
        self.assertEqual(trace["outcome"], "escape")
        self.assertEqual(trace["responsible"], regressed)
        self.assertEqual({r["release"]: r["state"] for r in trace["runs"]},
                         {base["release"]: "passed", regressed: "failed", repaired["release"]: "passed"})
        rows = self.c.call("check.debt", dict(project="p"))["records"]
        self.assertEqual({r["release"]: r["status"] for r in rows},
                         {regressed: "escaped", repaired["release"]: "verified"})
        incident = self.c.need("ticket", trace["escape"]["incident"])
        self.assertEqual(incident["kind"], "incident")
        self.assertEqual(self.c.need("deployment", "p")["active"], repaired["release"])
        score = self.scores()["summary"]
        self.assertEqual((score["unobserved"], score["eligible_misses"], score["missed_escapes"]), (0, 1, 1))

    def test_guarded_changes_remain_blocking_under_a_permissive_forecast(self):
        self.adopt()
        self.configure()
        self.stage(**{"migrations/new.sql": "select 1;"})
        proposal = choices("periodic")
        proposal["content"]["mode"] = "post_deploy"
        sealed = self.seal(proposal)
        self.assertIn("hard_to_undo", sealed["checks"]["load"]["reasons"])
        self.assertEqual(sealed["effective"], dict(content="blocking", load="blocking"))
        self.assertEqual(self.finish()["state"], "completed")
        self.assertEqual(self.c.all("deferral"), [])
        self.assertEqual(self.scores()["summary"]["vetoed"], 2)

    def test_coverage_bounds_and_roles(self):
        self.adopt()
        self.stage()
        for field, value in [("mode", "skip"), ("seconds", -1), ("seconds", True),
                             ("risk", 1.05), ("uncertainty", -0.3), ("argv", ["extra"])]:
            with self.subTest(field=field, value=value), self.code("invalid_prediction"):
                prediction = choices()
                prediction["load"][field] = value
                self.seal(prediction)
        with self.code("prediction_coverage"):
            self.seal({"content": choices()["content"]})
        self.c.role = "worker"
        with self.code("denied"):
            self.plan_before()
        with self.code("denied"):
            self.scores()
        self.c.role = "owner"
        self.assertEqual(self.c.all("check_prediction"), [])

    def test_elapsed_cost_and_uncertainty_are_kept_separate_from_passes(self):
        self.adopt()
        self.stage()
        self.seal()
        def timed(*args, **kwargs):
            return dict(bed.container(*args, **kwargs), elapsed=2.5)
        with patch.object(checks, "test_command", side_effect=timed):
            self.finish()
        report = self.scores()["summary"]
        self.assertEqual((report["timed"], report["mean_absolute_seconds_error"]), (2, 0.75))
        self.assertAlmostEqual(report["uncertainty"], 0.175)
        self.assertAlmostEqual(report["brier"], 0.00625)
        self.assertEqual(report["failure_rate"], 0)

    def test_cached_and_incomplete_evidence_is_not_a_fresh_observation(self):
        self.adopt()
        self.stage()
        self.seal()
        self.finish()
        trial = self.c.need("prediction_trial", self.cid)
        proof = self.c.need("verification", trial["run"])
        proof["tests"][0]["cached"] = True
        proof["tests"][1]["log_ref"] = "0" * 64
        self.c.put("verification", trial["run"], proof)
        score = self.scores()["summary"]
        self.assertEqual((score["cached"], score["unavailable"], score["measured"]), (1, 1, 0))
        self.assertIsNone(score["brier"])

    def test_post_deploy_observation_is_bound_to_the_original_release_and_artifact(self):
        self.start()
        self.stage(note="candidate")
        self.seal()
        release = self.c.need("release", self.finish()["release"])
        result = self.post(release)
        self.assertEqual(self.scores()["summary"]["measured"], 2)
        run, = result["runs"]
        for delta in [dict(project="another"), dict(artifact="other"), dict(runs=[None]),
                      dict(runs=[dict(run, release="older"), run]), dict(runs=[dict(run, artifact="other")])]:
            with self.subTest(fields=delta.keys()):
                self.c.put("post_deploy", release["id"], dict(result, **delta))
                score = self.scores()["summary"]
                self.assertEqual((score["measured"], score["unavailable"]), (1, 1))
        self.c.put("post_deploy", release["id"], result)
        self.assertEqual(self.scores()["summary"]["measured"], 2)

    def test_unavailable_first_periodic_observation_does_not_become_a_pass(self):
        self.first_outage("fast", "passed")

    def test_later_escape_remains_visible_after_an_unavailable_observation(self):
        self.first_outage("slow", "escape")

    def first_outage(self, value, later):
        import delivery_baseline

        self.adopt()
        self.deliver(first="base")
        self.configure()
        self.stage(load=value, note="verification")
        prediction = self.seal()
        rid = self.finish()["release"]
        with patch.object(delivery_baseline, "run_at", side_effect=core.Error("executor_unavailable")):
            trace, = self.c.call("check.periodic", dict(project="p"))["results"]
        self.assertEqual(trace["outcome"], "unavailable")
        self.assertEqual(trace["runs"][0]["release"], rid)
        self.assertNotIn("pins", trace["runs"][0])

        def score():
            result = self.scores()
            load, = [x for x in result["checks"] if x["check"] == "load"]
            self.assertEqual((load["state"], load["seconds"], load["release"]), ("unavailable", None, rid))
            stats = result["summary"]
            self.assertEqual((stats["unavailable"], stats["unobserved"], stats["measured"]), (1, 0, 1))
            self.assertFalse(result["live_changes"])
            return stats

        before = score()
        trace, = self.c.call("check.periodic", dict(project="p"))["results"]
        self.assertEqual(trace["outcome"], later)
        after = score()
        self.assertEqual((after["brier"], after["proposed_misses"]), (before["brier"], 0))
        self.assertEqual((after["escapes"], after["missed_escapes"]), (int(later == "escape"),) * 2)
        self.assertEqual(self.c.need("check_prediction", self.cid), prediction)

    def test_changed_verification_identity_earns_no_forecast_or_escape_credit(self):
        self.adopt()
        self.deliver(first="base")
        self.configure()
        self.stage(load="slow")
        self.seal()
        self.finish()
        self.c.call("check.periodic", dict(project="p"))
        trial = self.c.need("prediction_trial", self.cid)
        original = self.c.need("verification", trial["run"])
        self.assertEqual(self.scores()["summary"]["missed_escapes"], 1)
        get = self.c.get
        for delta in [dict(id="other"), dict(run="other"), dict(ticket="other"),
                      dict(manifest=dict(original["manifest"], pins={"src": "other"}))]:
            def swapped(kind, key, *args):
                if (kind, key) == ("verification", trial["run"]):
                    return dict(original, **delta)
                return get(kind, key, *args)

            with self.subTest(fields=list(delta)), patch.object(self.c, "get", side_effect=swapped):
                result = self.scores()
                stats = result["summary"]
                self.assertEqual((stats["measured"], stats["superseded"], stats["escapes"]), (0, 2, 0))
                self.assertEqual(result["coverage"]["project_escapes"], 1)
        self.assertEqual(self.c.need("verification", trial["run"]), original)

    def test_a_pass_needs_an_integer_exit_code_and_a_log_retained_for_this_run(self):
        self.adopt()
        self.stage()
        self.seal()
        self.finish()
        run = self.c.need("prediction_trial", self.cid)["run"]
        proof = self.c.need("verification", run)
        self.assertEqual(self.scores()["summary"]["measured"], 2)
        ref = self.c.blob(b"another verification")
        self.assertNotIn(ref, proof["evidence"])
        first, second = proof["tests"]
        for field in [dict(rc=False), dict(rc=0.0), dict(log_ref=ref)]:
            with self.subTest(field=field):
                self.c.put("verification", run, dict(proof, tests=[dict(first, **field), second]))
                result = self.scores()["summary"]
                self.assertEqual((result["measured"], result["unavailable"]), (1, 1))

    def test_unmapped_release_request_has_no_deferrable_checks(self):
        self.adopt()
        self.configure()
        p = self.project()
        self.t = self.c.call("release.request", dict(project="p", authorized=True, expected=p["rev"],
                                                  pins=bed.delivery.heads(p)))
        result = self.c.call("run", dict(ticket=self.t["id"], until="commit"))
        self.cid = result["candidate"]
        record = self.seal()
        self.assertEqual(record["impact"], "unknown")
        self.assertEqual(record["effective"], dict(content="blocking", load="blocking"))
        self.assertEqual(self.finish()["state"], "completed")
        self.assertEqual(self.c.all("deferral"), [])

    def test_project_reports_never_pool_predictions_or_results(self):
        self.adopt()
        self.stage()
        self.seal()
        self.finish()
        self.c.call("project.adopt", dict(id="other", repos={"src": str(self.src)},
                                           policy=dict(checks=[bed.CONTENT, bed.LOAD])))
        other = self.c.call("check.calibration", dict(project="other"))
        self.assertEqual(other["checks"], [])
        self.assertEqual(other["coverage"], dict(attempted=0, predicted=0, project_escapes=0))
        self.assertIsNone(other["summary"]["brier"])
        self.assertEqual(self.scores()["summary"]["measured"], 2)

    def check_brief(self, t, expected):
        import check_placement
        with patch.object(checks, "browser_identity", side_effect=AssertionError("worker pull probed a browser")):
            advertised = check_placement.advertised(self.c, self.project(), t)
        self.assertEqual(advertised, sorted(expected))
        self.cid = self.c.call("run", dict(ticket=t["id"], until="commit"))["candidate"]
        self.assertEqual(sorted(self.plan_before()["checks"]), advertised)
        candidate = self.c.need("candidate", self.cid)
        self.c.role = "worker"
        self.c.actor = self.c.need("attempt", candidate["attempt"])["worker"]
        proposal = {key: choices()["content"] for key in advertised}
        self.assertEqual(check_placement.returned(self.c, candidate, proposal), "recorded")
        self.c.role = self.c.actor = "owner"
        self.assertEqual(self.c.need("check_prediction", self.cid)["choices"], proposal)

    def scoped(self):
        bound = dict(id="limit", argv=["python3", "verify.py", dict(decision="hold", field="days")],
                     applies_to=["src/bookings/**"], cases=["hold"])
        fields = dict(days=dict(type="integer", label="Days", sources=[dict(repo="src", path="policy.json",
                                                                            pointer="/days")]))
        rule = dict(scope="Library holds", audience=["owner"], fields=fields)
        self.c.call("project.adopt", dict(id="p", repos={"src": str(self.src)},
                                          policy=dict(checks=[bed.CONTENT, bound], intent=dict(hold=rule))))

    def test_brief_omits_out_of_scope_commands(self):
        self.scoped()
        t = self.change(scope=["src/view.py"], **{"view.py": "price = 10\n"})
        self.check_brief(t, ["content"])

    def test_brief_includes_generated_document_control(self):
        self.scoped()
        t = self.change(scope=["src/guide.md"], **{"guide.md": "# New guidance\n"})
        self.check_brief(t, ["content", "millwright.document"])

    def test_brief_includes_the_required_environment_on_static_tickets(self):
        import delivery_readiness
        self.c.call("project.adopt", dict(id="p", repos={"src": str(self.src)},
                    policy=dict(static_only=True, environment=dict(mode="required"))))
        t = self.ticket(verification={"Correct content": dict(path="src/text", equals="right\n")},
                        edits=[{"src": "diff --git a/text b/text\n--- a/text\n+++ b/text\n"
                                      "@@ -1 +1 @@\n-right\n\\ No newline at end of file\n+right\n"}])
        self.check_brief(t, [delivery_readiness.CONTROL])

    def test_unresolved_commands_do_not_offer_or_execute_a_guess(self):
        import check_placement
        self.scoped()
        ticket = self.ticket(scope=["src/bookings/**"])
        self.assertEqual(check_placement.advertised(self.c, self.project(), ticket), [])
        self.assertFalse(self.c.all("check_prediction"))
        self.assertIn("unbound_intent:hold", self.c.call("explain", dict(ticket=ticket["id"]))["reasons"])

    def test_invalid_worker_packet_does_not_gain_control_permissions(self):
        import check_placement
        self.adopt()
        self.stage()
        cand = self.c.need("candidate", self.cid)
        self.c.role, self.c.actor = "worker", "somebody"
        with self.code("denied"):
            check_placement.returned(self.c, cand, choices())
        self.c.actor = self.c.need("attempt", cand["attempt"])["worker"]
        self.assertEqual(check_placement.returned(self.c, cand, {}), "rejected")
        self.c.role = self.c.actor = "owner"
        self.assertIsNone(self.c.get("check_prediction", self.cid))
        self.assertEqual(self.finish()["state"], "completed")

    def test_measurement_of_the_same_baseline_is_already_known(self):
        p = self.adopt()
        baseline = self.c.call("check.baseline", dict(project="p"))
        self.t = self.c.call("release.request", dict(project="p", authorized=True, expected=p["rev"],
                                                  pins=baseline["pins"]))
        self.cid = self.c.call("run", dict(ticket=self.t["id"], until="commit"))["candidate"]
        with self.code("results_known"):
            self.plan_before()

    def test_rejected_transfer_never_offers_or_records_a_prediction(self):
        import check_placement

        with patch.object(check_placement, "advertised") as offered, \
                patch.object(check_placement, "returned") as returned:
            for op in ("worker.pull", "worker.return"):
                with self.code("worker_token_required"):
                    self.c.call(op, dict(prediction=choices()))
            offered.assert_not_called()
            returned.assert_not_called()

    def test_worker_prediction_uses_only_the_accepted_transfer(self):
        import agents
        import check_placement

        self.adopt()
        self.stage()
        cand = self.c.need("candidate", self.cid)
        lease = self.c.need("attempt", cand["attempt"])
        self.c.role, self.c.actor = "worker", lease["worker"]
        try:
            budget = dict(expires=12345, seconds=30)
            base = dict(attempt=lease["id"], fence=lease["fence"], context=dict(budget=budget))
            with patch.object(agents, "handle", return_value=base) as acquire:
                request = dict(ticket=self.t["id"], expected=self.t["rev"])
                result = self.c.call("worker.pull", request)
                acquire.assert_called_once_with(self.c, "worker.pull", request)
                self.assertEqual(result["context"], dict(budget=budget, predictable_checks=["content", "load"]))
                self.assertEqual(result["fence"], lease["fence"])
            submitted = dict(candidate=self.cid, state="submitted")
            args = dict(attempt=lease["id"], fence=lease["fence"], tree="a"*64, patches={})
            with patch.object(agents, "handle", return_value=submitted) as submit, \
                    patch.object(check_placement, "returned", return_value="recorded") as returned:
                result = self.c.call("worker.return", dict(args, prediction=choices()))
                submit.assert_called_once_with(self.c, "worker.return", args)
                returned.assert_called_once_with(self.c, cand, choices())
                self.assertEqual(result, dict(submitted, prediction="recorded"))
        finally:
            self.c.role = self.c.actor = "owner"
