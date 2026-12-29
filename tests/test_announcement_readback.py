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
        target = dict(origin="https://example.invalid", credential="private-grant", format="email",
                      audience="public", corrections=True, consent_until=2000)
        self.c.put("grant", "news", dict(url=target["origin"]))
        self.c.put("grant", target["credential"], dict(url=target["origin"]))
        self.c.put("project", "site", dict(managed=False, mirrors=[], policy=dict(destinations=dict(news=target))))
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
            if self.fault == "dropped":
                raise OSError("lost before acceptance")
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
        if self.fault == "private":
            observed.update(state="recipient@example.org", subject="Updated hours")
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

    def test_unconfirmed_ci_is_not_an_announcement(self):
        spec = dict(id="sample", origin="https://example.invalid", credential="news",
                    no_charge=True, cases=["sample"], verifier="test")
        self.fault = "lost"
        with self.assertRaises(Error):
            transport.attest(self.c, {"id": "site"}, spec, dict(pins={}, artifact="example"))
        self.reopen()
        self.assertEqual(self.status(), [])

    def status(self, project="site"):
        before = self.c.db.total_changes
        with patch.object(sys, "path", [str(ROOT / "engine"), *sys.path]), patch.object(
            self, "open", side_effect=AssertionError("status contacted receiver")
        ):
            from readiness import handle
            report = handle(self.c, "mission.status", dict(project=project))
        self.assertEqual(self.c.db.total_changes, before)
        return report["announcement_readbacks"]

    def one_pending(self, result, *, started=1000, destination="news"):
        row, = self.status()
        self.assertEqual(set(row), {"effect", "destination", "started", "last_readback", "next"})
        self.assertEqual(row["effect"], self.writes[-1].split("/")[-1])
        self.assertEqual((row["destination"], row["started"], row["last_readback"]),
                         (destination, started, result))
        self.assertIn("receiver", row["next"])
        self.assertIn("notes.compensate", row["next"])
        for value in ("Updated hours", "example.invalid", "private-grant", "recipient@example.org"):
            self.assertNotIn(value, json.dumps(row))

    def test_lost_write_stays_visible_after_the_hold(self):
        self.fault = "dropped"
        with self.assertRaises(Error):
            self.publish()
        self.assertFalse(self.accepted)
        self.clock += 59
        self.assertEqual(self.status(), [])
        self.clock += 1
        self.one_pending("not_observed")
        with self.assertRaises(Error):
            self.publish()
        self.one_pending("absent")
        self.reopen()
        self.one_pending("absent")
        self.assertEqual(len(self.writes), 1)

    def test_waiting_does_not_reset_intent_and_confirmation_clears_it(self):
        self.fault = "queued"
        with self.assertRaises(Error):
            self.publish()
        self.reopen()
        with self.assertRaises(Error):
            self.publish()
        self.one_pending("waiting")
        self.fault = None
        self.assertTrue(self.publish()["sent"])
        self.assertEqual(self.status(), [])
        self.assertEqual(len(self.writes), 1)

    def test_status_is_local_to_the_owner_and_project(self):
        self.c.put("project", "other", dict(managed=False, mirrors=[], policy={}))
        self.fault = "lost"
        with self.assertRaises(Error):
            self.publish()
        self.reopen()
        self.assertEqual(self.status("other"), [])
        self.one_pending("not_observed")
        self.c.role = "worker"
        with self.assertRaises(Error) as denied:
            self.status()
        self.assertEqual(denied.exception.code, "denied")

    def test_readback_failure_is_attributed_to_one_intent(self):
        self.fault = "offline"
        with self.assertRaises(Error):
            self.publish()
        self.reopen()
        self.assertEqual(self.status(), [])
        self.fault = "lost"
        with self.assertRaises(Error):
            self.publish()
        self.reopen()
        for fail, outcome in (("offline", "unavailable"), ("incomplete", "invalid_receipt")):
            self.fault = fail
            with self.assertRaises(Error):
                self.publish()
            self.one_pending(outcome, started=1061)
            self.reopen()
        self.assertEqual(len(self.writes), 1)

    def test_correction_does_not_expose_receiver_data(self):
        sent = self.publish()
        self.c.put("release", "release", dict(state="withdrawn", manifest=dict(version="1.0.1")))
        args = dict(release="release", receipt=sent["receipt"])
        self.fault = "private"
        with self.assertRaises(Error):
            transport.compensate(self.c, args)
        self.reopen()
        self.one_pending("waiting")
        self.fault = None
        transport.compensate(self.c, args)
        self.assertEqual(self.status(), [])
        self.assertEqual(len(self.writes), 2)

    def test_legacy_intent_does_not_guess_a_destination(self):
        self.fault = "lost"
        with self.assertRaises(Error):
            self.publish()
        record, = self.c.all("delivery_effect")
        old = {k: record[k] for k in ("action", "project", "started", "state", "ref", "attempt", "body_hash")}
        self.c.put("delivery_effect", record["id"], old)
        self.c.commit()
        self.reopen()
        self.one_pending("unknown", destination=None)
        self.fault = "lag"
        with self.assertRaises(Error):
            self.publish()
        self.one_pending("absent", destination=None)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(len(self.accepted), 1)

    def test_receipts_are_independent_even_on_one_grant(self):
        self.fault = "queued"
        with self.assertRaises(Error):
            self.publish()
        self.clock += 9
        self.fault = "lost"
        with self.assertRaises(Error):
            transport.publish(self.c, dict(project="site", destination="news", draft="two"),
                              dict(id="two", body="New date", format="email", language="en"))
        self.reopen()
        self.fault = "lag"
        with self.assertRaises(Error):
            self.publish()
        rows = self.status()
        self.assertEqual([r["started"] for r in rows], [1000, 1009])
        self.assertEqual([r["effect"] for r in rows], [path.split("/")[-1] for path in self.writes])
        self.assertEqual([r["last_readback"] for r in rows], ["absent", "not_observed"])
        self.reopen()
        self.fault = None
        self.assertTrue(self.publish()["sent"])
        self.assertEqual(self.status(), rows[1:])
        self.assertEqual(len(self.writes), 2)

    def test_status_withholds_an_address_used_as_an_alias(self):
        site = self.c.need("project", "site")
        dest = site["policy"]["destinations"]
        dest["recipient@example.org"] = dest.pop("news")
        self.c.put("project", "site", site)
        self.fault = "lost"
        with self.assertRaises(Error):
            transport.publish(self.c, dict(project="site", destination="recipient@example.org", draft="one"),
                              dict(id="one", body="Updated hours", format="email", language="en"))
        self.reopen()
        effect, = self.c.all("delivery_effect")
        self.assertNotIn("recipient@example.org", json.dumps(effect))
        self.one_pending("not_observed", destination=None)
