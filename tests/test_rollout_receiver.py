"""A fake HTTP boundary with the same grant, receipts and observer protocol as a remote receiver."""
import hashlib
import hmac
import io
import json
import urllib.error
from unittest.mock import patch

import test_rollout as base
from test_assurance import core, delivery


def mac(key, data):
    return hmac.new(key.encode(), data.encode(), hashlib.sha256).hexdigest()


class Receiver:
    def __init__(self):
        self.key = core.uid()
        self.active = None
        self.canary = None
        self.receipts = {}
        self.writes = []
        self.lose = None
        self.corrupt = False

    def open(self, req, **kw):
        path, data = req.selector, req.data or b""
        _, method, key = path.split("/")
        assert req.get_header("X-signature") == mac(self.key, req.method+"\n"+path+"\n"+core.digest(data))
        assert req.get_header("Idempotency-key") == key
        if req.method == "PUT":
            assert path not in self.receipts
            self.writes.append(path)
            body = json.loads(data)
            if method in ("canaries", "releases"):
                manifest = body["manifest"]
                assert core.digest(manifest) == key and manifest["previous"] == self.active
                receipt = dict(release=key, artifact=manifest["artifact"], healthy=True)
                if method == "canaries":
                    assert self.canary is None and body["expires"] > core.now()
                    self.canary = key
                    receipt.update(previous=self.active, exposure=manifest["rollout"]["first_exposure_percent"],
                                   expires=body["expires"])
                else:
                    self.active = key
            elif method == "promotions":
                assert body["release"] == self.canary and body["previous"] == self.active
                assert body["expires"] > core.now()
                self.active, self.canary = self.canary, None
                receipt = dict(effect=key, applied=True, **body)
                self.receipts["/releases/"+self.active] = dict(
                    release=self.active, artifact=body["artifact"], healthy=True, exposure=100)
            elif method == "rollbacks":
                assert body["expected"] == (self.canary or self.active)
                self.active, self.canary = body["restore"], None
                receipt = dict(applied=True, expected=body["expected"], active=self.active, artifact=body["artifact"])
            else:
                raise AssertionError(method)
            self.receipts[path] = receipt
            if method == self.lose:
                self.lose = None
                raise TimeoutError()
        if path not in self.receipts:
            raise urllib.error.HTTPError(path, 404, "Not found", {}, None)
        data = core.canonical(self.receipts[path]).encode()
        reply = io.BytesIO(data)
        signature = mac(self.key, "RECEIPT\n"+path+"\n"+core.digest(data))
        reply.headers = {"X-Signature": "0"*64 if self.corrupt else signature}
        return reply


class RemoteCase(base.bed.Case):
    start = base.Rollout.start
    deploy = base.Rollout.deploy
    change = base.Rollout.change
    deliver = base.Rollout.deliver
    post = base.Rollout.post

    def setUp(self):
        super().setUp()
        self.receiver = Receiver()
        self.enterContext(patch("urllib.request.build_opener", return_value=self.receiver))
        self.observer = core.uid()
        url = "https://deployment.invalid"
        for ref, key, action in [("receiver", self.receiver.key, "deploy"), ("observer", self.observer, "telemetry:health")]:
            path = self.root/ref
            path.write_text(key)
            path.chmod(0o600)
            self.c.call("credential.grant", dict(ref=ref, action=action, file=str(path), project="p",
                        actors=["owner"], expires=core.now()+1200, **(dict(url=url) if ref=="receiver" else {})))
        self.target = dict(origin=url, credential="receiver")
        self.telemetry = dict(source="health", credential="observer")

    def sample(self, r, seq=1, **kw):
        sample = dict(dict(event="sample"+str(seq), release=r["id"], samples=100, p95=25, duplicates=0,
                      healthy=True, errors=0, source="health", cohort=r["exposure"], sequence=seq, at=core.now()), **kw)
        body = core.canonical(["millwright.telemetry.v1", self.c.instance, "p", sample])
        return dict(sample, signature=mac(self.observer, body))

    def observe(self, r, seq=1, **kw):
        return self.c.call("release.observe", self.sample(r, seq, **kw))

    def later(self, r, **kw):
        with patch("time.time", return_value=core.now()+1):
            return self.observe(r, **kw)


class Enrollment(RemoteCase):
    def test_existing_target_can_add_its_first_observer_when_enrolling(self):
        p = self.adopt(remote_target=self.target)
        _, first = self.deliver(initial="v1")
        self.base = self.c.need("release", first["release"])
        self.assertNotIn("telemetry", p["policy"])
        policy = dict(p["policy"], required=[base.RULE], remote_target=dict(self.target, progressive=True),
                      telemetry=self.telemetry)
        self.c.call("project.policy", dict(project="p", expected=p["rev"], policy=policy))
        self.configure(base.SETTINGS)
        self.assertEqual(delivery.production(self.c, self.base), self.base["receipt"])
        r = self.deploy()
        self.post(r)
        self.assertEqual(self.later(r)["state"], "active")
        self.assertEqual(self.later(self.c.need("release", r["id"]), seq=2, healthy=False)["state"], "withdrawn")
        self.assertEqual(self.receiver.active, self.base["id"])

    def test_observer_replacement_target_change_and_other_policy_changes_stay_fenced(self):
        import delivery_rollout
        policy = dict(required=[base.RULE], remote_target=dict(self.target, progressive=True), telemetry=self.telemetry)
        for earlier in (dict(remote_target=self.target, telemetry=dict(self.telemetry, source="former")),
                        dict(remote_target=dict(self.target, origin="https://old.invalid")),
                        dict(remote_target=self.target, required=["payment"])):
            self.assertFalse(delivery_rollout.compatible(policy, delivery.serving_policy(earlier)))


class Remote(RemoteCase):
    def setUp(self):
        super().setUp()
        self.start(remote_target=dict(self.target, progressive=True), telemetry=self.telemetry)

    def test_unavailable_reads_before_sending_do_not_strand_the_cohort(self):
        r = self.deploy()
        self.post(r)
        original = self.receiver.open
        for seq, endpoint, skip in [(1, "/canaries/", 1), (2, "/promotions/", 0)]:
            reads = []
            def stall(req, **kw):
                if req.method == "GET" and req.selector.startswith(endpoint):
                    reads.append(req.selector)
                    if len(reads) > skip:
                        raise TimeoutError()
                return original(req, **kw)
            with patch.object(self.receiver, "open", stall), self.code("deployment_uncertain"):
                self.later(r, seq=seq)
            current = self.c.need("release", r["id"])
            self.assertEqual(current["state"], "canary")
            self.assertNotIn("activating", current)
            self.assertEqual(len(self.receiver.writes), 2)
            self.assertEqual(self.receiver.active, self.base["id"])
            self.assertEqual(self.c.call("release.reconcile", dict(release=r["id"]))["state"], "canary")
        self.assertEqual([p["state"] for p in self.c.all("promotion")], ["not_sent", "not_sent"])
        self.assertEqual(self.later(r, seq=3)["state"], "active")
        self.assertEqual(len(self.receiver.writes), 3)
        self.assertEqual(self.receiver.active, r["id"])

    def test_negative_second_canary_read_restores_without_sending_a_promotion(self):
        r = self.deploy()
        self.post(r)
        original = self.receiver.open
        reads = []
        def worsen(req, **kw):
            if req.method == "GET" and req.selector.startswith("/canaries/"):
                reads.append(req.selector)
                if len(reads) == 2:
                    self.receiver.receipts[req.selector]["healthy"] = False
            return original(req, **kw)
        with patch.object(self.receiver, "open", worsen):
            result = self.later(r)
        self.assertEqual(result["state"], "withdrawn")
        self.assertEqual(self.receiver.active, self.base["id"])
        self.assertFalse(any(path.startswith("/promotions/") for path in self.receiver.writes))
        self.assertNotEqual(self.c.need("ticket", r["manifest"]["ticket"])["state"], "completed")

    def test_lost_request_with_no_receipt_is_never_resent(self):
        r = self.deploy()
        self.post(r)
        original = self.receiver.open
        attempts = []
        def drop(req, **kw):
            if req.selector.startswith("/promotions/") and req.method == "PUT":
                attempts.append(req.selector)
                raise TimeoutError()
            return original(req, **kw)
        with patch.object(self.receiver, "open", drop):
            with self.code("deployment_uncertain"):
                self.later(r)
            with self.code("deployment_uncertain"):
                self.c.call("release.reconcile", dict(release=r["id"]))
            with self.code("promotion_pending"):
                self.later(r, seq=2)
        self.assertEqual(len(attempts), 1)
        self.assertTrue(self.c.need("release", r["id"])["activating"])
        self.assertEqual(self.receiver.active, self.base["id"])

    def test_remote_healthy_canary_needs_post_deploy_and_signed_observation(self):
        r = self.deploy()
        self.assertEqual(self.receiver.canary, r["id"])
        self.assertEqual(self.receiver.active, self.base["id"])
        with self.code("stale_telemetry"):
            self.observe(r, cohort=100)
        self.assertEqual(self.observe(r)["state"], "canary")
        self.assertEqual(self.post(r)["state"], "passed")
        active = self.later(r, seq=2)
        self.assertEqual((active["state"], self.receiver.active), ("active", r["id"]))
        self.assertEqual(delivery.production(self.c, active), active["receipt"])
        self.assertEqual(len(self.receiver.writes), 3)
        self.assertEqual(self.later(active, seq=3, duplicates=1)["state"], "withdrawn")
        self.assertEqual(self.receiver.active, self.base["id"])

    def test_lost_promotion_acknowledgement_is_read_back_without_resending(self):
        r = self.deploy()
        self.post(r)
        self.receiver.lose = "promotions"
        with self.code("deployment_uncertain"):
            self.later(r)
        self.assertEqual((self.receiver.active, len(self.receiver.writes)), (r["id"], 3))
        self.assertEqual(self.c.need("deployment", "p")["active"], self.base["id"])
        for _ in range(2):
            active = self.c.call("release.reconcile", dict(release=r["id"]))
            self.assertEqual(active["state"], "active")
        self.assertEqual(len(self.receiver.writes), 3)
        self.assertEqual(self.c.need("ticket", r["manifest"]["ticket"])["state"], "completed")

    def test_lost_install_reply_only_resumes_the_canary(self):
        self.receiver.lose = "canaries"
        with self.code("deployment_uncertain"):
            self.deploy()
        rid = self.c.need("deployment", "p")["pending"]
        self.assertEqual(self.receiver.canary, rid)
        canary = self.c.call("release.reconcile", dict(release=rid))
        self.assertEqual((canary["state"], canary["exposure"]), ("canary", 17))
        self.assertEqual(self.c.need("ticket", canary["manifest"]["ticket"])["state"], "observing")
        self.assertEqual((self.receiver.active, len(self.receiver.writes)), (self.base["id"], 2))
        self.post(canary)
        self.assertEqual(self.later(canary)["state"], "active")

    def test_unverified_receipt_and_changed_exposure_block_advance(self):
        r = self.deploy()
        self.receiver.corrupt = True
        with self.code("deployment_uncertain"):
            self.observe(r)
        self.receiver.corrupt = False
        self.receiver.receipts["/canaries/"+r["id"]]["exposure"] = 100
        with self.code("deployment_uncertain"):
            self.observe(r, seq=2)
        self.assertEqual(self.receiver.active, self.base["id"])

    def test_rollback_objective_includes_lost_readback(self):
        r = self.deploy()
        self.receiver.lose = "rollbacks"
        with self.code("deployment_uncertain"):
            self.observe(r, healthy=False)
        pending = self.c.need("release", r["id"])
        self.assertEqual(pending["state"], "paused")
        with patch("delivery_rollout.now", return_value=pending["restoring"]["start"]+7):
            delivery.expire_flags(self.c)
        withdrawn = self.c.need("release", r["id"])
        self.assertEqual(withdrawn["state"], "withdrawn")
        self.assertFalse(withdrawn["restoration"]["met"])
        self.assertEqual(withdrawn["restoration"]["seconds"], 7)
        self.assertEqual(len(self.receiver.writes), 3)

    def test_signed_unhealthy_readback_triggers_recovery(self):
        r = self.deploy()
        self.receiver.receipts["/canaries/"+r["id"]]["healthy"] = False
        self.c.call("tick", {})
        self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")
        self.assertEqual(self.receiver.active, self.base["id"])
        self.assertIsNone(self.receiver.canary)

    def test_lost_rollback_reply_after_full_exposure_recovers_on_idle_tick(self):
        r = self.deploy()
        self.post(r)
        active = self.later(r)
        self.receiver.lose = "rollbacks"
        with self.code("deployment_uncertain"):
            self.later(active, seq=2, healthy=False)
        count = len(self.receiver.writes)
        self.c.call("tick", {})
        self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")
        self.assertEqual(len(self.receiver.writes), count)
        self.assertEqual(self.receiver.active, self.base["id"])

    def test_revoked_observer_blocks_fresh_work_and_restores_the_target(self):
        r = self.deploy()
        self.c.call("credential.revoke", dict(ref="observer"))
        with patch("execution.run", side_effect=AssertionError("no work after revocation")):
            result = self.post(r)
        self.assertEqual(result["reason"], "observer_unavailable")
        self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")
        self.assertIsNone(self.receiver.canary)

    def test_sample_collected_before_post_deploy_is_too_old_to_widen(self):
        r = self.deploy()
        early = core.now()
        with patch("time.time", return_value=early + 15):
            self.post(r)
            with self.code("stale_telemetry"):
                self.observe(r, at=early)
            self.assertEqual(self.receiver.canary, r["id"])
            self.assertEqual(self.later(r, seq=2)["state"], "active")

    def test_same_second_sample_cannot_establish_order_even_when_delivered_later(self):
        r = self.deploy()
        finish = core.now()+10
        with patch("time.time", return_value=finish):
            early = self.sample(r)
            self.assertEqual(self.post(r)["runs"][-1]["finished"], finish)
            ambiguous = self.sample(r, seq=2)
        with patch("time.time", return_value=finish+1):
            for request in (early, ambiguous):
                with self.code("stale_telemetry"):
                    self.c.call("release.observe", request)
                self.assertEqual(self.receiver.canary, r["id"])
                self.assertEqual(len(self.receiver.writes), 2)
                self.assertFalse(self.c.all("promotion"))
            self.assertEqual(self.observe(r, seq=3)["state"], "active")
            self.assertEqual(len(self.receiver.writes), 3)

    def test_same_second_negative_observation_still_withdraws(self):
        r = self.deploy()
        with patch("time.time", return_value=core.now()+10):
            self.post(r)
            self.assertEqual(self.observe(r, healthy=False)["state"], "withdrawn")
        self.assertEqual(self.receiver.active, self.base["id"])
        self.assertIsNone(self.receiver.canary)

    def test_older_same_second_promotion_can_be_withdrawn_but_never_reused(self):
        r = self.deploy()
        with patch("time.time", return_value=core.now()+5):
            self.post(r)
            self.receiver.lose = "promotions"
            # Simulate the previous controller's inclusive timestamp comparison.
            with patch("delivery_rollout.after_checks"), self.code("deployment_uncertain"):
                self.observe(r)
            self.assertEqual(self.receiver.active, r["id"])
            with self.code("stale_telemetry"):
                self.c.call("release.reconcile", dict(release=r["id"]))
            with self.code("promotion_pending"):
                self.later(r, seq=2)
            self.assertEqual(len(self.receiver.writes), 3)
            self.c.call("release.rollback", dict(release=r["id"]))
        self.assertEqual(len(self.receiver.writes), 4)
        self.assertEqual(self.receiver.active, self.base["id"])
        self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")

    def promote_first(self):
        first = self.base
        r = self.deploy()
        self.post(r)
        self.base = self.later(r)
        return first

    def test_bad_predecessor_before_first_canary_write_restores_without_installing(self):
        first = self.promote_first()
        self.receiver.receipts["/releases/"+self.base["id"]]["healthy"] = False
        with self.code("predecessor_unhealthy"):
            self.deliver(nextfile="beta")
        self.assertIsNone(self.receiver.canary)
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(len(self.receiver.writes), 4)
        self.assertEqual(self.receiver.receipts[self.receiver.writes[-1]]["expected"], self.base["id"])
        r, = [x for x in self.c.all("release") if x["manifest"]["previous"] == self.base["id"]]
        self.assertEqual(r["state"], "withdrawn")
        self.assertNotIn("canary_until", r)
        self.assertNotIn("receipt", r)
        self.assertIsNone(self.c.need("deployment", "p")["pending"])
        self.assertEqual(self.c.need("ticket", r["manifest"]["ticket"])["state"], "suspended")
        self.assertEqual(len(self.c.all("incident")), 2)
        self.assertEqual(self.c.need("incident", self.base["id"])["cause"], "unhealthy predecessor on readback")

    def test_malformed_predecessor_before_first_canary_is_not_evidence_of_failure(self):
        self.promote_first()
        path = "/releases/"+self.base["id"]
        previous = self.receiver.receipts[path]
        self.receiver.receipts[path] = dict(previous, artifact="wrong", healthy=False)
        with self.code("predecessor_unconfirmed"):
            self.deliver(nextfile="beta")
        rid = self.c.need("deployment", "p")["pending"]
        reservation = self.c.need("release", rid)
        cancel = dict(release=rid, expected=reservation["rev"])
        self.assertNotIn("canary_until", reservation)
        self.assertEqual(reservation["install_refusal"]["state"], "not_sent")
        with self.code("deployment_uncertain"):
            self.c.call("release.cancel_unsent", cancel)
        with self.code("installation_uncertain"):
            self.c.call("release.rollback", dict(release=rid))
        self.receiver.receipts[path] = previous
        with self.code("installation_uncertain"):
            self.c.call("release.reconcile", dict(release=rid))
        ticket = self.c.need("release", rid)["manifest"]["ticket"]
        self.assertEqual(self.c.need("ticket", ticket)["state"], "suspended")
        self.assertFalse(self.c.all("incident"))
        self.assertEqual(self.receiver.active, self.base["id"])
        self.assertEqual(len(self.receiver.writes), 3)
        deployment = self.c.need("deployment", "p")
        verified = self.c.need("verified", "p")
        with patch.object(self.c, "actor", "other"), self.code("denied"):
            self.c.call("release.cancel_unsent", cancel)
        for wrong in (dict(release=rid), dict(cancel, expected=True), dict(cancel, retry=True)):
            with self.code("invalid_cancellation"):
                self.c.call("release.cancel_unsent", wrong)
        cleared = self.c.call("release.cancel_unsent", cancel)
        self.assertEqual(cleared["state"], "withdrawn")
        self.assertEqual(cleared["cancelled_unsent"], reservation["rev"])
        self.assertEqual(self.c.need("ticket", ticket)["state"], "suspended")
        self.assertEqual(self.c.need("verified", "p"), verified)
        self.assertEqual(self.c.need("deployment", "p")["sequence"], deployment["sequence"])
        self.assertIsNone(self.c.need("deployment", "p")["pending"])
        with patch.object(self.receiver, "open", side_effect=AssertionError("repeated read")):
            self.assertEqual(self.c.call("release.cancel_unsent", cancel), cleared)
            with self.code("stale_revision"):
                self.c.call("release.cancel_unsent", dict(cancel, expected=reservation["rev"]+2))
        self.assertFalse(self.c.all("incident"))
        self.assertEqual(len(self.receiver.writes), 3)

    def test_cancel_needs_the_original_unsent_reservation_and_suspended_attempt(self):
        with patch.object(self.receiver, "open", side_effect=TimeoutError()), self.code("predecessor_unconfirmed"):
            self.deliver(nextfile="beta")
        need = self.c.need
        d = need("deployment", "p")
        r = need("release", d["pending"])
        marker = r["install_refusal"]
        cand = need("candidate", r["manifest"]["candidate"])
        t = need("ticket", cand["ticket"])
        slot = need("attempt", cand["attempt"])
        project = need("project", "p")
        variants = [
            ("release", r, dict(install_refusal=None)),
            ("release", r, dict(install_refusal=dict(marker, state="pending"))),
            ("release", r, dict(canary_until=core.now()+60)),
            ("release", r, dict(receipt={})),
            ("release", r, dict(activating="other")),
            ("release", r, dict(restoring={})),
            ("attempt", slot, dict(state="active")),
            ("ticket", t, dict(attempt="new")),
            ("ticket", t, dict(last_attempt="new")),
            ("ticket", t, dict(cause="stale_intent")),
            ("deployment", d, dict(sequence=d["sequence"]+1)),
            ("deployment", d, dict(active="other")),
            ("deployment", d, dict(pending="other")),
        ]
        for kind, row in (("ticket", t), ("attempt", slot), ("release", r), ("project", project),
                          ("candidate", cand), ("deployment", d)):
            variants.append((kind, row, dict(rev=row["rev"]+1)))
        for kind, row, changes in variants:
            def altered(k, key):
                return dict(row, **changes) if (k, key) == (kind, row["id"]) else need(k, key)

            expected = "stale_revision" if kind == "release" and "rev" in changes else "installation_uncertain"
            with self.subTest(kind=kind, fields=list(changes)), patch.object(self.c, "need", side_effect=altered), \
                    patch.object(self.receiver, "open", side_effect=AssertionError("unexpected target access")), \
                    self.code(expected):
                self.c.call("release.cancel_unsent", dict(release=r["id"], expected=r["rev"]))
        self.assertEqual(need("deployment", "p"), d)
        self.assertEqual(need("release", r["id"]), r)

    def test_delayed_cancel_can_never_resume_a_remote_withdrawal(self):
        first = self.promote_first()
        with patch.object(self.receiver, "open", side_effect=TimeoutError()), self.code("predecessor_unconfirmed"):
            self.deliver(nextfile="beta")
        r = self.c.need("release", self.c.need("deployment", "p")["pending"])
        cancel = dict(release=r["id"], expected=r["rev"])
        read = self.receiver.open

        def unavailable(req, **kw):
            if req.selector.startswith("/rollbacks/"):
                raise TimeoutError()
            return read(req, **kw)

        with patch.object(self.receiver, "open", side_effect=unavailable), self.code("deployment_uncertain"):
            self.later(self.base, seq=2, healthy=False)
        self.c.db.rollback()
        self.c.lock()
        withdrawal = self.c.need("release", r["id"])
        self.assertEqual(withdrawal["state"], "withdrawing")
        with patch.object(self.receiver, "open", side_effect=AssertionError("unexpected target access")):
            with self.code("stale_revision"):
                self.c.call("release.cancel_unsent", cancel)
            with self.code("installation_uncertain"):
                self.c.call("release.cancel_unsent", dict(cancel, expected=withdrawal["rev"]))
        self.assertEqual(self.c.need("release", r["id"]), withdrawal)
        self.assertEqual(self.receiver.active, self.base["id"])
        self.assertEqual(len(self.receiver.writes), 3)
        self.c.call("tick", {})
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(len(self.receiver.writes), 4)

    def test_lost_install_then_bad_predecessor_requires_the_canary_receipt(self):
        first = self.promote_first()
        self.receiver.lose = "canaries"
        with self.code("deployment_uncertain"):
            self.deliver(nextfile="beta")
        rid = self.receiver.canary
        self.assertNotIn("install_refusal", self.c.need("release", rid))
        with self.code("installation_uncertain"):
            self.c.call("release.rollback", dict(release=rid))
        with self.code("installation_uncertain"):
            self.c.call("release.cancel_unsent", dict(release=rid, expected=self.c.need("release", rid)["rev"]))
        self.receiver.receipts["/releases/"+self.base["id"]]["healthy"] = False
        path = "/canaries/"+rid
        receipt = self.receiver.receipts.pop(path)
        with self.code("deployment_uncertain"):
            self.c.call("release.reconcile", dict(release=rid))
        self.assertEqual(self.c.need("release", rid)["state"], "withdrawing")
        self.assertEqual(len(self.receiver.writes), 4)
        self.receiver.receipts[path] = receipt
        self.c.call("tick", {})
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(len(self.receiver.writes), 5)
        self.assertEqual(self.receiver.receipts[self.receiver.writes[-1]]["expected"], rid)
        self.assertEqual(self.c.need("release", rid)["state"], "withdrawn")
        ticket = self.c.need("release", rid)["manifest"]["ticket"]
        self.assertEqual(self.c.need("ticket", ticket)["state"], "suspended")
        self.assertEqual(len(self.c.all("incident")), 2)

    def interrupt_read(self, release, seq):
        read = self.receiver.open

        def offline(request, **kw):
            if request.method == "GET" and request.selector.startswith("/rollbacks/"):
                raise TimeoutError()
            return read(request, **kw)

        with patch.object(self.receiver, "open", side_effect=offline), self.code("deployment_uncertain"):
            self.later(release, seq=seq, healthy=False)
        self.c.db.rollback()
        self.c.lock()
        record, = self.c.all("rollback")
        self.assertEqual(record["state"], "not_sent")
        self.assertEqual(record["payload"]["expected"], self.receiver.canary)
        self.assertEqual(len(self.receiver.writes), 4)
        return record

    def test_first_read_error_during_paired_withdrawal_retries_only_the_unsent_change(self):
        first = self.promote_first()
        pending = self.deploy(nextfile="beta")
        record = self.interrupt_read(self.base, 2)
        self.assertEqual(record["payload"]["restore"], first["id"])
        self.c.call("tick", {})
        self.c.call("tick", {})
        self.assertEqual(self.receiver.writes[4:], ["/rollbacks/"+record["id"]])
        self.assertEqual(self.c.need("rollback", record["id"])["state"], "confirmed")
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(self.c.need("release", pending["id"])["state"], "withdrawn")

    def test_an_unsent_withdrawal_does_not_require_a_receipt_for_the_bad_predecessor(self):
        first = self.promote_first()
        pending = self.deploy(nextfile="beta")
        record = self.interrupt_read(pending, 1)
        self.assertEqual(record["payload"]["restore"], self.base["id"])
        self.assertEqual(self.later(self.base, seq=2, healthy=False)["state"], "withdrawn")
        self.assertEqual(len(self.receiver.writes), 5)
        self.assertNotIn("/rollbacks/"+record["id"], self.receiver.writes)
        self.assertEqual(self.receiver.receipts[self.receiver.writes[-1]]["expected"], pending["id"])
        self.assertEqual(self.receiver.active, first["id"])

    def test_uncertain_single_withdrawal_is_read_only_even_after_another_read_fails(self):
        r = self.deploy()
        self.receiver.lose = "rollbacks"
        with self.code("deployment_uncertain"):
            self.observe(r, healthy=False)
        self.c.db.rollback()
        self.c.lock()
        writes = self.receiver.writes.copy()
        path = writes[-1]
        receipt = self.receiver.receipts.pop(path)
        with patch.object(self.receiver, "open", side_effect=TimeoutError()):
            self.c.call("tick", {})
        self.c.call("tick", {})
        record, = self.c.all("rollback")
        self.assertEqual(record["state"], "pending")
        self.assertFalse(self.c.all("incident"))
        self.receiver.receipts[path] = receipt
        self.c.call("tick", {})
        self.assertEqual(self.receiver.writes, writes)
        self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")

    def test_bad_active_during_canary_restores_directly_after_lost_reply(self):
        first = self.promote_first()
        pending = self.deploy(nextfile="beta")
        self.receiver.lose = "rollbacks"
        with patch("time.time", return_value=core.now()+2):
            bad = self.sample(self.base, seq=2, healthy=False)
            with self.code("deployment_uncertain"):
                self.c.call("release.observe", bad)
        self.c.db.rollback()
        self.c.lock()
        self.assertEqual(self.receiver.active, first["id"])
        self.assertIsNone(self.receiver.canary)
        for r in (self.base, pending):
            self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawing")
        writes = list(self.receiver.writes)
        self.assertEqual(len(writes), 5)
        path = writes[-1]
        self.assertEqual(self.receiver.receipts[path]["expected"], pending["id"])
        receipt = self.receiver.receipts.pop(path)
        self.c.call("tick", {})
        self.assertEqual(self.c.need("release", pending["id"])["state"], "withdrawing")
        self.receiver.receipts[path] = dict(receipt, artifact="wrong")
        self.c.call("tick", {})
        self.assertFalse(self.c.all("incident"))
        self.receiver.receipts[path] = receipt
        self.c.call("tick", {})
        self.assertEqual(self.receiver.writes, writes)
        self.assertEqual(self.c.need("deployment", "p")["active"], first["id"])
        self.assertEqual(len(self.c.all("incident")), 2)
        for r in (self.base, pending):
            self.assertEqual(self.c.need("release", r["id"])["state"], "withdrawn")
        self.assertEqual(self.c.call("release.observe", bad)["state"], "withdrawn")
        self.assertEqual(self.receiver.writes, writes)

    def test_lost_canary_install_can_only_be_read_back_before_withdrawal(self):
        first = self.promote_first()
        self.receiver.lose = "canaries"
        with self.code("deployment_uncertain"):
            self.deploy(nextfile="beta")
        rid = self.receiver.canary
        path = "/canaries/"+rid
        receipt = self.receiver.receipts.pop(path)
        with self.code("deployment_uncertain"):
            self.later(self.base, seq=2, healthy=False)
        self.assertEqual(len(self.receiver.writes), 4)
        with self.code("pending_release"):
            self.c.call("release.reconcile", dict(release=rid))
        self.receiver.receipts[path] = receipt
        self.c.call("tick", {})
        self.assertEqual(len(self.receiver.writes), 5)
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(self.c.need("release", rid)["receipt"], receipt)
        self.assertEqual(self.c.need("release", rid)["state"], "withdrawn")

    def test_confirm_interrupted_prior_withdrawal_before_changing_active(self):
        first = self.promote_first()
        pending = self.deploy(nextfile="beta")
        self.receiver.lose = "rollbacks"
        with self.code("deployment_uncertain"):
            self.observe(pending, healthy=False)
        start = self.c.need("release", pending["id"])["restoring"]["start"]
        path = self.receiver.writes[-1]
        receipt = self.receiver.receipts.pop(path)
        with self.code("rollback_uncertain"):
            self.later(self.base, seq=2, duplicates=1)
        self.assertEqual(len(self.receiver.writes), 5)
        self.assertEqual(self.receiver.active, self.base["id"])
        self.receiver.receipts[path] = receipt
        self.c.call("tick", {})
        self.assertEqual(len(self.receiver.writes), 6)
        self.assertEqual(self.receiver.receipts[self.receiver.writes[-1]]["expected"], self.base["id"])
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(self.c.need("release", pending["id"])["restoration"]["start"], start)
        self.assertEqual(self.c.need("deployment", "p")["active"], first["id"])

    def test_active_fails_after_canary_promotion_reply_was_lost(self):
        first = self.promote_first()
        pending = self.deploy(nextfile="beta")
        self.post(pending)
        self.receiver.lose = "promotions"
        with self.code("deployment_uncertain"):
            self.later(pending)
        self.assertEqual(self.receiver.active, pending["id"])
        self.assertEqual(self.later(self.base, seq=2, errors=4)["state"], "withdrawn")
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(len(self.receiver.writes), 6)
        with self.code("stale_candidate"):
            self.c.call("release.reconcile", dict(release=pending["id"]))
        self.assertEqual(len(self.receiver.writes), 6)

    def test_unhealthy_predecessor_read_prevents_promotion(self):
        first = self.promote_first()
        r = self.deploy(nextfile="beta")
        self.post(r)
        self.receiver.receipts["/releases/"+self.base["id"]]["healthy"] = False
        self.assertEqual(self.later(r)["state"], "withdrawn")
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(len(self.receiver.writes), 5)
        self.assertTrue(self.receiver.writes[-1].startswith("/rollbacks/"))
        self.assertEqual(self.c.need("release", self.base["id"])["state"], "withdrawn")
        self.assertCountEqual([p["state"] for p in self.c.all("promotion")], ["confirmed", "not_sent"])

    def test_mismatched_predecessor_health_cannot_trigger_a_write(self):
        first = self.promote_first()
        r = self.deploy(nextfile="beta")
        self.post(r)
        path = "/releases/"+self.base["id"]
        previous = self.receiver.receipts[path]
        for seq, changed in enumerate((dict(exposure=17), dict(artifact="wrong"), dict(release=first["id"])), 1):
            self.receiver.receipts[path] = dict(previous, healthy=False, **changed)
            with self.code("deployment_uncertain"):
                self.later(r, seq=seq)
            self.assertEqual(len(self.receiver.writes), 4)
            self.assertFalse(self.c.all("incident"))
            self.assertEqual(self.receiver.canary, r["id"])
        self.receiver.receipts[path] = previous
        self.assertEqual(self.later(r, seq=4)["state"], "active")

    def test_signed_unhealthy_full_readback_withdraws_after_promotion(self):
        r = self.deploy()
        self.post(r)
        original = self.receiver.open

        def unhealthy(req, **kw):
            if req.method == "GET" and req.selector == "/releases/"+r["id"]:
                self.receiver.receipts[req.selector]["healthy"] = False
            return original(req, **kw)

        with patch.object(self.receiver, "open", unhealthy):
            result = self.later(r)
        self.assertEqual(result["state"], "withdrawn")
        self.assertEqual(self.receiver.active, self.base["id"])
        self.assertEqual(len(self.receiver.writes), 4)
        self.assertEqual(self.c.need("ticket", r["manifest"]["ticket"])["state"], "suspended")
        self.assertEqual(self.c.all("promotion")[0]["state"], "confirmed")

    def test_lost_promotion_reply_followed_by_bad_readback_never_completes_ticket(self):
        r = self.deploy()
        self.post(r)
        self.receiver.lose = "promotions"
        with self.code("deployment_uncertain"):
            self.later(r)
        self.receiver.receipts["/releases/"+r["id"]]["healthy"] = False
        result = self.c.call("release.reconcile", dict(release=r["id"]))
        self.assertEqual(result["state"], "withdrawn")
        self.assertEqual(len(self.receiver.writes), 4)
        self.assertEqual(self.receiver.active, self.base["id"])
        self.assertEqual(self.c.need("ticket", r["manifest"]["ticket"])["state"], "suspended")

    def test_receiver_reports_unhealthy_fallback_during_withdrawal(self):
        first = self.promote_first()
        r = self.deploy(nextfile="beta")
        self.receiver.receipts["/releases/"+self.base["id"]]["healthy"] = False
        self.assertEqual(self.observe(r, healthy=False)["state"], "withdrawn")
        self.assertEqual(self.receiver.active, first["id"])
        self.assertEqual(len(self.receiver.writes), 6)
        self.assertEqual(self.c.need("deployment", "p")["active"], first["id"])
        for ref in (self.base, r):
            self.assertEqual(self.c.need("incident", ref["id"])["restored"], first["id"])
