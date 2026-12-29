"""An announcement receiver may accept a write before its lookup can see it."""

import hashlib
import hmac
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
try:
    from core import Context, Error
    import delivery_transport as transport
finally:
    sys.path.pop(0)


class AnnouncementReadback(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "home"
        self.c = Context(self.home, "trial", True)
        self.addCleanup(lambda: self.c.close())
        self.clock = 1000
        self.enterContext(patch.object(transport, "now", lambda: self.clock))
        self.enterContext(patch.object(transport, "secret", return_value="example"))
        self.enterContext(patch.object(transport.urllib.request, "build_opener", return_value=self))
        target = dict(origin="https://example.invalid", credential="news", format="email",
                      audience="public", corrections=True, consent_until=2000)
        self.c.put("grant", "news", dict(url=target["origin"]))
        self.c.put("project", "site", dict(policy=dict(destinations=dict(news=target))))
        self.c.put("deployment", "site", dict(active="release"))
        self.c.commit()
        self.writes, self.accepted = [], {}
        self.fault = None

    def reopen(self):
        self.c.close()
        self.c = Context(self.home, "retry")
        self.clock += 61

    def open(self, req, *, timeout):
        path = req.selector
        if req.get_method() == "PUT":
            if self.fault == "interrupted":
                raise SystemExit("controller stopped before delivery")
            self.writes.append(path)
            row = dict(id=path.split("/")[-1], input=hashlib.sha256(req.data).hexdigest(), state="sent")
            if path.startswith("/checks/"):
                body = json.loads(req.data)
                row.update(state="passed", subject=body["subject"], verifier="test", cases={"sample": "passed"})
            self.accepted.setdefault(path, row)
            if self.fault == "lost":
                raise OSError("reply lost after acceptance")
        elif self.fault == "offline":
            raise OSError("initial lookup failed")
        elif self.fault in ("lag", "lag-once") or path not in self.accepted:
            if self.fault == "lag-once":
                self.fault = None
            raise HTTPError(req.full_url, 404, "absent", {}, io.BytesIO())
        observed = self.accepted[path].copy()
        if self.fault == "queued":
            observed["state"] = "queued"
        if self.fault == "incomplete":
            del observed["state"]
        raw = json.dumps(observed).encode()
        reply = io.BytesIO(raw)
        message = "RECEIPT\n" + path + "\n" + hashlib.sha256(raw).hexdigest()
        reply.headers = {"X-Signature": hmac.new(b"example", message.encode(), "sha256").hexdigest()}
        return reply

    def publish(self):
        return transport.publish(self.c, dict(project="site", destination="news", draft="one"),
                                 dict(id="one", body="Updated hours", format="email", language="en"))

    def lost_then_hidden(self, send, fault="lost", error="service_unavailable"):
        self.fault = fault
        with self.assertRaises(Error) as first:
            send()
        self.assertEqual(first.exception.code, error)
        before = self.writes.copy()
        self.reopen()
        self.fault = "lag"
        with self.assertRaises(Error):
            send()
        self.assertEqual((len(self.writes), len(self.accepted)), (len(before), len(before)))
        self.reopen()
        self.fault = None
        result = send()
        self.assertEqual(result, send())
        self.assertEqual(self.writes, before)
        return result

    def test_publish_reconciles_without_repeating(self):
        sent = self.lost_then_hidden(self.publish)
        self.assertEqual(self.writes, ["/announcements/" + sent["receipt"]])

    def test_withdrawal_reconciles_without_repeating(self):
        sent = self.publish()
        self.c.put("release", "release", dict(state="withdrawn", manifest=dict(version="1.0.1")))
        args = dict(release="release", receipt=sent["receipt"])
        result = self.lost_then_hidden(lambda: transport.compensate(self.c, args))
        self.assertNotEqual(result["correction"], sent["receipt"])
        self.assertEqual(self.writes[-1], "/announcements/" + result["correction"])

    def test_waiting_receipt_does_not_permit_resubmission(self):
        self.lost_then_hidden(self.publish, "queued", "announcement_pending")

    def test_incomplete_receipt_is_uncertain(self):
        self.lost_then_hidden(self.publish, "incomplete")

    def test_interruption_after_commit_leaves_readback_only(self):
        self.fault = "interrupted"
        with self.assertRaises(SystemExit):
            self.publish()
        self.reopen()
        self.fault = None
        self.assertEqual(self.c.all("delivery_effect")[0]["state"], "pending")
        with self.assertRaises(Error):
            self.publish()
        self.assertEqual(self.writes, [])

    def test_failed_initial_lookup_allows_first_write(self):
        self.fault = "offline"
        with self.assertRaises(Error):
            self.publish()
        self.fault = None
        with self.assertRaises(Error):
            self.publish()
        self.assertEqual(self.writes, [])
        self.reopen()
        self.assertTrue(self.publish()["sent"])
        self.assertEqual(len(self.writes), 1)

    def test_no_charge_ci_distinguishes_readback_from_retry(self):
        spec = dict(id="sample", origin="https://example.invalid", credential="news",
                    no_charge=True, cases=["sample"], verifier="test")
        manifest = dict(pins={}, artifact="example")

        def check(readback=False):
            return transport.attest(self.c, {"id": "site"}, spec, manifest, readback=readback)

        self.fault = "lost"
        with self.assertRaises(Error):
            check()
        self.reopen()
        self.fault = "lag"
        with self.assertRaises(Error):
            check(readback=True)
        self.assertEqual(len(self.writes), 1)
        self.reopen()
        self.fault = "lag-once"
        self.assertEqual(check()["state"], "passed")
        self.assertEqual(self.writes, [self.writes[0]] * 2)
        self.assertEqual(len(self.accepted), 1)
