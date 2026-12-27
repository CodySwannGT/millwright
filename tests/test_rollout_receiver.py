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

    def observe(self, r, seq=1, **kw):
        sample = dict(dict(event="sample"+str(seq), release=r["id"], samples=100, p95=25, duplicates=0,
                      healthy=True, errors=0, source="health", cohort=r["exposure"], sequence=seq, at=core.now()), **kw)
        body = core.canonical(["millwright.telemetry.v1", self.c.instance, "p", sample])
        return self.c.call("release.observe", dict(sample, signature=mac(self.observer, body)))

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
        self.assertEqual(self.observe(r)["state"], "active")
        self.assertEqual(self.observe(self.c.need("release", r["id"]), seq=2, healthy=False)["state"], "withdrawn")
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
                self.observe(r, seq=seq)
            current = self.c.need("release", r["id"])
            self.assertEqual(current["state"], "canary")
            self.assertNotIn("activating", current)
            self.assertEqual(len(self.receiver.writes), 2)
            self.assertEqual(self.receiver.active, self.base["id"])
            self.assertEqual(self.c.call("release.reconcile", dict(release=r["id"]))["state"], "canary")
        self.assertEqual([p["state"] for p in self.c.all("promotion")], ["not_sent", "not_sent"])
        self.assertEqual(self.observe(r, seq=3)["state"], "active")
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
            result = self.observe(r)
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
                self.observe(r)
            with self.code("deployment_uncertain"):
                self.c.call("release.reconcile", dict(release=r["id"]))
            with self.code("promotion_pending"):
                self.observe(r, seq=2)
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
        active = self.observe(r, seq=2)
        self.assertEqual((active["state"], self.receiver.active), ("active", r["id"]))
        self.assertEqual(delivery.production(self.c, active), active["receipt"])
        self.assertEqual(len(self.receiver.writes), 3)
        self.assertEqual(self.observe(active, seq=3, duplicates=1)["state"], "withdrawn")
        self.assertEqual(self.receiver.active, self.base["id"])

    def test_lost_promotion_acknowledgement_is_read_back_without_resending(self):
        r = self.deploy()
        self.post(r)
        self.receiver.lose = "promotions"
        with self.code("deployment_uncertain"):
            self.observe(r)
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
        self.assertEqual(self.observe(canary)["state"], "active")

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
        active = self.observe(r)
        self.receiver.lose = "rollbacks"
        with self.code("deployment_uncertain"):
            self.observe(active, seq=2, healthy=False)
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
            self.assertEqual(self.observe(r, seq=2)["state"], "active")
