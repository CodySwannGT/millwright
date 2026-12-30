"""The real candidate, signed release and gateway decisions with an offline check runner."""
from unittest.mock import patch

import test_assurance as bed
from test_assurance import core, delivery, checks, assurance

RULE = "millwright.progressive"
PLACEMENT = {"load": {"mode": "post_deploy", "severity": "low"}}
SETTINGS = dict(placement=PLACEMENT, first_exposure_percent=17, rollback_objective_seconds=6)


class Rollout(bed.Case):
    change = bed.Delivery.change
    deliver = bed.Delivery.deliver

    def start(self, settings=SETTINGS, **options):
        self.adopt(required=[RULE], **options)
        self.configure(settings)
        t, result = self.deliver(initial="v1")
        self.assertEqual(result["state"], "completed", result.get("cause"))
        initial = self.c.need("release", result["release"])
        self.assertEqual(initial["manifest"]["assurance"]["deferred"], [])
        self.assertEqual([x["rule"] for x in self.c.need("proof", result["candidate"])["tests"]],
                         ["content", "load"])
        self.base = initial
        return initial

    def deploy(self, **changes):
        t, result = self.deliver(**(changes or {"banner": "beta"}))
        self.assertEqual(result["state"], "observing", result.get("cause"))
        r = self.c.need("release", result["release"])
        self.assertEqual(r["state"], "canary")
        self.assertEqual(self.c.need("deployment", "p")["active"], self.base["id"])
        return r

    def post(self, r):
        return self.c.call("check.post_deploy", dict(release=r["id"]))

    def signal(self, r, name="sample", **extra):
        return self.c.call("release.observe", dict(dict(release=r["id"], event=name, healthy=True,
                                                       samples=120, errors=0, p95=75, duplicates=0), **extra))

    def test_healthy_samples_alone_cannot_expand_exposure(self):
        self.start()
        r = self.deploy()
        self.assertEqual(r["exposure"], 17)
        self.assertNotIn("acceptance", r["manifest"])  # A pre-upgrade observe must stop at its acceptance guard.
        self.assertEqual(r["manifest"]["rollout"]["post_deploy"], ["load"])
        self.assertEqual(self.c.need("release", self.base["id"])["state"], "active")
        self.assertEqual(self.signal(r)["state"], "canary")
        self.assertEqual(self.c.need("deployment", "p")["pending"], r["id"])
        with patch.object(checks, "test_command", wraps=bed.container) as command:
            outcome = self.post(r)
            self.assertEqual(self.post(r), outcome)
            self.assertEqual(command.call_count, 1)
            self.assertEqual(core.digest(command.call_args.args[0].read_bytes()), r["manifest"]["artifact"])
        self.assertEqual(outcome["state"], "passed")
        self.assertEqual(self.c.call("check.debt", dict(project="p"))["outstanding"], 0)
        self.assertEqual(self.signal(r)["state"], "canary")  # Exact redelivery of the earlier sample.
        active = self.signal(r, "later")
        self.assertEqual((active["state"], active["exposure"]), ("active", 100))
        self.assertEqual(self.signal(r, "later"), active)
        self.assertEqual(self.c.need("ticket", r["manifest"]["ticket"])["state"], "completed")
        self.assertEqual(self.c.need("release", self.base["id"])["state"], "retired")
        self.c.call("audit.verify", {})

    def test_failure_restores_previous_release_and_tightens_placement(self):
        self.start()
        r = self.deploy(load="slow")
        result = self.post(r)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(self.post(r), result)
        self.assertEqual(self.c.need("deployment", "p")["active"], self.base["id"])
        self.assertIsNone(self.c.need("deployment", "p")["pending"])
        withdrawn = self.c.need("release", r["id"])
        self.assertEqual((withdrawn["state"], withdrawn["exposure"]), ("withdrawn", 0))
        restored = withdrawn["restoration"]
        self.assertEqual(restored["objective_seconds"], 6)
        self.assertTrue(restored["met"])
        self.assertEqual(self.c.need("ticket", r["manifest"]["ticket"])["state"], "suspended")
        self.assertEqual(self.c.need("incident", r["id"])["restored"], self.base["id"])
        self.assertEqual(len(self.c.all("escape")), 1)
        self.assertIn("open_escape", self.plan(["elsewhere"])["assurance"]["reasons"]["load"])
        with self.code("stale_release"):
            self.signal(r)

    def test_unavailable_execution_rolls_back_without_claiming_a_defect(self):
        self.start()
        r = self.deploy()
        with patch.object(checks, "test_command", side_effect=core.Error("executor_unavailable")):
            self.assertEqual(self.post(r)["state"], "unavailable")
        self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")
        self.assertEqual(self.c.all("escape"), [])

    def test_bad_telemetry_wins_while_a_check_is_running(self):
        self.start()
        r = self.deploy()
        def race(*args, **kw):
            self.c.lock()
            try:
                self.assertEqual(self.signal(r, "duplicates", duplicates=1)["state"], "withdrawn")
            finally:
                self.c.unlock()
            return bed.container(*args, **kw)
        with patch.object(checks, "test_command", side_effect=race):
            result = self.post(r)
        self.assertNotEqual(result["state"], "passed")
        self.assertEqual(self.c.need("deployment", "p")["active"], self.base["id"])
        self.assertIsNone(self.c.need("deployment", "p")["pending"])

    def test_scheduler_does_one_fresh_check_and_recovers_expired_lease(self):
        self.start()
        r = self.deploy()
        import delivery_rollout
        with patch.object(checks, "test_command", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.post(r)
        interrupted = self.c.need("post_deploy", r["id"])
        self.assertEqual(interrupted["state"], "running")
        with patch.object(checks, "test_command", side_effect=AssertionError("lease still owned")):
            delivery_rollout.schedule(self.c)
        self.c.put("post_deploy", r["id"], dict(interrupted, expires=core.now()-1))
        delivery_rollout.schedule(self.c)
        self.assertEqual(self.c.need("post_deploy", r["id"])["state"], "passed")
        self.assertEqual(self.signal(r)["state"], "active")

    def test_deadline_and_error_signals_do_not_depend_on_post_deploy(self):
        self.start()
        r = self.deploy()
        self.assertEqual(self.signal(r, errors=4)["state"], "withdrawn")
        self.assertEqual(self.c.need("deployment", "p")["active"], self.base["id"])

    def test_migration_paths_keep_every_check_before_exposure(self):
        self.start()
        t, result = self.deliver(**{"migrations/add.sql": "select 1;", "load": "slow"})
        self.assertEqual(result["state"], "repair")
        self.assertIsNone(self.c.need("deployment", "p")["pending"])
        self.assertEqual(self.c.all("deferral"), [])

    def test_owner_and_immutable_rollout_cap(self):
        self.start()
        r = self.deploy()
        self.c.role = "worker"
        with self.code("denied"):
            self.post(r)
        self.c.role = "owner"
        with self.code("invalid_post_deploy"):
            self.c.call("check.post_deploy", dict(release=r["id"], percent=100))
        self.assertEqual(self.c.need("release", r["id"])["exposure"], 17)

    def test_enrollment_preserves_only_the_same_target(self):
        import readiness_operations
        self.adopt()
        _, result = self.deliver(first="v1")
        self.base = self.c.need("release", result["release"])
        p = self.project()
        args = dict(project="p", expected=p["rev"], policy=dict(p["policy"], required=[RULE]))
        self.c.call("project.policy", args)
        self.assertEqual(readiness_operations.delivery(self.c, self.project())["reason"], "rollout_approval_required")
        self.assertEqual(delivery.production(self.c, self.base), self.base["receipt"])
        self.configure(SETTINGS)
        r = self.deploy()
        changed = dict(args["policy"], configuration={"feature": "changed"})
        with self.code("pending_release"):
            self.c.call("project.policy", dict(args, expected=self.project()["rev"], policy=changed))
        self.assertEqual(self.signal(r, healthy=False)["state"], "withdrawn")
        self.c.call("project.policy", dict(args, expected=self.project()["rev"], policy=changed))
        with self.code("policy_changed"):
            delivery.production(self.c, self.base)
        self.assertFalse(assurance.approval_valid(self.project(), assurance.stored(self.c, self.project())))

    def test_idle_tick_expires_canary_without_a_dispatch_worker(self):
        self.start()
        r = self.deploy()
        self.assertFalse(self.c.need("system", "instance")["autonomous"])
        with patch("time.time", return_value=r["flag"]["expires"] + 9):
            self.c.call("tick", {})
        withdrawn = self.c.need("release", r["id"])
        self.assertEqual(withdrawn["state"], "withdrawn")
        self.assertEqual(withdrawn["restoration"]["seconds"], 9)
        self.assertFalse(withdrawn["restoration"]["met"])
        self.assertIsNone(self.c.get("post_deploy", r["id"]))

    def test_partial_negative_signal_reverts_even_if_latency_is_missing(self):
        self.start()
        r = self.deploy()
        outcome = self.c.call("release.observe", dict(release=r["id"], event="errors", errors=3, samples=100))
        self.assertEqual(outcome["state"], "withdrawn")

    def test_post_deploy_failure_after_measured_predecessor_tightens_policy(self):
        self.start()
        r = self.deploy()
        self.post(r)
        self.base = self.signal(r)
        next_release = self.deploy(load="slow")
        self.assertEqual(self.post(next_release)["state"], "failed")
        self.assertEqual([e["release"] for e in self.c.all("escape")], [next_release["id"]])
        self.assertEqual(self.c.need("deployment", "p")["active"], r["id"])

    def next_canary(self):
        self.start()
        first = self.base
        r = self.deploy()
        self.post(r)
        self.base = self.signal(r)
        return first, self.deploy(nextfile="stable")

    def test_positive_active_signal_and_stale_operator_rollback_do_not_affect_canary(self):
        _, r = self.next_canary()
        self.assertEqual(self.signal(self.base, "good")["state"], "active")
        with self.code("stale_release"):
            self.c.call("release.rollback", dict(release=self.base["id"]))
        self.assertEqual(self.c.need("deployment", "p")["pending"], r["id"])
        self.post(r)
        self.assertEqual(self.signal(r)["state"], "active")
        self.assertFalse(self.c.all("incident"))

    def test_active_regression_during_unlocked_check_withdraws_both_once(self):
        first, r = self.next_canary()

        def race(*args, **kw):
            self.c.lock()
            try:
                self.assertEqual(self.signal(self.base, "bad", healthy=False)["state"], "withdrawn")
            finally:
                self.c.unlock()
            return bed.container(*args, **kw)

        with patch.object(checks, "test_command", side_effect=race):
            self.assertEqual(self.post(r)["state"], "superseded")
        self.assertEqual(self.c.need("deployment", "p")["active"], first["id"])
        self.assertIsNone(self.c.need("deployment", "p")["pending"])
        self.assertEqual(len(self.c.all("incident")), 2)
        for ref in (self.base, r):
            saved = self.c.need("release", ref["id"])
            self.assertEqual(saved["state"], "withdrawn")
            self.assertEqual(self.c.need("incident", ref["id"])["restored"], first["id"])
            self.assertEqual(self.c.need("ticket", ref["manifest"]["ticket"])["state"], "suspended")
        before = self.c.need("deployment", "p")
        self.assertEqual(self.signal(self.base, "bad", healthy=False)["state"], "withdrawn")
        with self.code("stale_release"):
            self.signal(r)
        self.assertEqual(self.c.need("deployment", "p"), before)
        self.assertFalse(self.c.all("escape"))

    def test_failed_restore_serves_neither_release_and_keeps_original_deadline(self):
        import delivery_gateway
        import ops_retirement

        first, r = self.next_canary()
        def fail(*args):
            raise core.Error("target_mismatch")
        with patch.object(delivery, "production", fail), self.code("target_mismatch"):
            self.signal(self.base, "bad", errors=3)
        self.c.db.rollback()
        self.c.lock()
        for ref in (self.base, r):
            record = self.c.need("release", ref["id"])
            self.assertEqual(record["state"], "withdrawing")
            self.assertTrue(assurance.exposed(record))
        with self.code("pending_release"):
            self.configure(SETTINGS)
        with patch.object(ops_retirement, "boundary"), self.code("DRAIN_FIRST"):
            ops_retirement.check_scope(self.c)
        self.assertFalse(self.c.all("incident"))
        with self.code("not_serving"):
            delivery_gateway.select(self.c, dict(subject="pilot", project="p", enabled=True, expires=core.now()+60))
        with self.code("pending_release"):
            self.c.call("release.run", dict(candidate=r["manifest"]["candidate"]))
        with self.code("pending_release"):
            self.c.call("release.reconcile", dict(release=r["id"]))
        with self.code("stale_release"):
            self.signal(r)
        saved = self.c.need("release", r["id"])
        with patch("time.time", return_value=saved["restoring"]["start"]+7):
            self.c.call("tick", {})
        self.assertEqual(self.c.need("deployment", "p")["active"], first["id"])
        self.assertFalse(self.c.need("release", r["id"])["restoration"]["met"])

    def test_failed_initial_target_cannot_count_as_restored_service(self):
        self.start()
        r = self.deploy()
        self.c.call("release.observe", dict(release=self.base["id"], event="slow", p95=1001))
        for ref in (self.base, r):
            restoration = self.c.need("release", ref["id"])["restoration"]
            self.assertFalse(restoration["available"])
            self.assertFalse(restoration["met"])
        d = self.c.need("deployment", "p")
        self.assertIsNone(d["active"])
        self.assertIsNone(d["pending"])

    def test_stable_cohorts_exclude_nonpilots_and_above_limit_pilots(self):
        import delivery_gateway
        def bucket(subject):
            return int(core.digest([self.c.instance, "p", subject])[:8], 16) % 100
        people = [str(i) for i in range(2000)]
        first, outside = [s for s in people if bucket(s) < 17][:2]
        above = next(s for s in people if bucket(s) >= 17)
        self.start(pilot_subjects=[first, above])
        r = self.deploy()
        def target(subject):
            session = dict(subject=subject, project="p", enabled=True, expires=core.now()+60)
            return delivery_gateway.select(self.c, session)[0]["id"]
        self.assertEqual([target(s) for s in (first, above, outside, first)],
                         [r["id"], self.base["id"], self.base["id"], r["id"]])
        self.signal(r, samples=2)
        self.assertEqual(target(first), self.base["id"])

    def test_empty_success_does_not_count_as_a_pass(self):
        self.start()
        r = self.deploy()
        empty = dict(rule="load", state="passed", rc=0, missing=[], log="OK", observed=0, passed_cases=[])
        with patch.object(checks, "test_command", return_value=empty):
            result = self.post(r)
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")
        self.assertEqual(self.c.all("escape"), [])

    def test_changed_post_deploy_command_cannot_be_executed(self):
        self.start()
        r = self.deploy()
        run = self.c.need("verification", r["manifest"]["run"])
        run["plan"]["deferred"][0]["argv"] = ["unreviewed"]
        self.c.put("verification", run["id"], run)
        with self.code("proof_required"), patch("execution.run", side_effect=AssertionError("unreviewed")):
            self.post(r)
        self.assertEqual(self.signal(r)["state"], "canary")

    def test_post_deploy_demands_a_recognized_control_and_distinct_observer(self):
        with self.code("invalid_progressive_delivery"):
            self.adopt(required=[RULE, RULE])
        with self.code("unsupported_remote_canary"):
            self.adopt(required=[RULE], remote_target=dict(credential="deployment", origin="https://unused.invalid"))
        with self.code("unsupported_remote_canary"):
            self.adopt(required=[RULE], remote_target=dict(
                progressive=True, credential="both", origin="https://unused.invalid"),
                telemetry=dict(source="test", credential="both"))
