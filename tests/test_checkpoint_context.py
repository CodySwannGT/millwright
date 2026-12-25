"""Bind the worker summary to the actual saved tree, prior failure and check."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
from core import Context, canonical, digest
from checkpoint_context import external_wait


class WaitHistory(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = c = Context(root / "service", "history", True)
        self.addCleanup(c.close)
        self.intent = {"offer": 2}
        self.head = "2" * 40
        self.wait = dict(project="store", repo="front", run="private run name",
                         commit=self.head, number=3, check="private check name")
        self.ticket = dict(id="deals", version=4, project="store", last_attempt="old",
                           checkpoint="draft", wait=self.wait)
        self.old = dict(work=dict(id="deals"), prior_failure=dict(
            candidate="rejected", run="test-2", failures=[{"condition": "private value"}]))
        self.proof = c.put("proof", "rejected", dict(project="store", ticket="deals", candidate="rejected",
            run="test-2", state="failed", passed=False, evidence=["private proof"]))
        self.context = c.blob(canonical(self.old).encode())
        self.attempt = c.put("attempt", "old", dict(state="waiting", ticket="deals", version=4,
            context=self.context, fence="private fence", intent=self.intent))
        self.candidate = c.put("candidate", "first", dict(project="store", ticket="deals", attempt="old",
            pins={"front": self.head}, bases={"front": "1" * 40}))
        files = {"front/private": ["a" * 64, True]}
        self.saved = c.put("checkpoint", "draft", dict(context=self.context, ticket="deals", attempt="old",
            candidate="first", bases=self.candidate["bases"], files=files, digest=digest(files),
            recipe={"argv": ["private command"]}))

    def view(self, **changes):
        return external_wait(self.c, dict(self.ticket, **changes), self.intent)

    def test_only_historical_references_not_authority_or_protected_values(self):
        self.assertNotIn("prior_check", self.view()["checkpoint"])
        self.c.put("callback", digest(self.wait), dict(self.wait, result="success"))
        view = external_wait(self.c, self.ticket, {"offer": 3})
        self.assertEqual(view, {"checkpoint": dict(
            id="draft", digest=self.saved["digest"], candidate="first",
            verification_required=True, intent_changed=True,
            earlier_failure={"candidate": "rejected", "run": "test-2"},
            prior_check=dict(commit=self.head, receipt=digest(self.wait), number=3, result="success"))})
        self.assertNotIn("private", json.dumps(view))
        self.assertFalse(self.view()["checkpoint"]["intent_changed"])
        self.assertTrue(self.view(version=5)["checkpoint"]["intent_changed"])

    def test_wrong_revision_or_repeated_run_cannot_supply_an_answer(self):
        for field, value in dict(run="other", check="other", number=2).items():
            self.c.put("callback", digest(self.wait), dict(self.wait, result="success", **{field: value}))
            self.assertNotIn("prior_check", self.view()["checkpoint"])
        self.c.put("callback", digest(self.wait), dict(self.wait, result="inconclusive"))
        self.assertEqual(self.view()["checkpoint"]["prior_check"]["result"], "inconclusive")
        self.assertNotIn("prior_check", self.view(wait=dict(self.wait, number=4))["checkpoint"])
        self.assertFalse(self.view(wait=dict(self.wait, commit="3" * 40)))
        self.assertFalse(self.view(wait=dict(self.wait, repo="backend")))

    def test_no_lookup_on_ordinary_work_and_no_cross_scope_summary(self):
        with mock.patch.object(self.c, "get", side_effect=AssertionError):
            self.assertFalse(self.view(checkpoint=None))
            self.assertFalse(self.view(wait=None))
        for change in (dict(id="other"), dict(project="other"), dict(last_attempt="later"), dict(checkpoint="absent")):
            self.assertFalse(self.view(**change))
        for kind, entry, changes in [
            ("candidate", self.candidate, dict(project="other", ticket="other", attempt="wrong")),
            ("attempt", self.attempt, dict(state="active", context="other", ticket="other")),
            ("checkpoint", self.saved, dict(ticket="other", digest="0" * 64))]:
            for field, value in changes.items():
                with self.subTest(kind=kind, field=field):
                    self.c.put(kind, entry["id"], dict(entry, **{field: value}))
                    self.assertFalse(self.view())
                    self.c.put(kind, entry["id"], entry)

    def test_before_any_submission_the_wait_must_match_the_base(self):
        self.c.put("checkpoint", "draft", dict(self.saved, candidate=None))
        self.assertFalse(self.view())
        wait = dict(self.wait, commit="1" * 40)
        self.c.put("callback", digest(wait), dict(wait, result="failure"))
        view = self.view(wait=wait)["checkpoint"]
        self.assertIsNone(view["candidate"])
        self.assertEqual(view["prior_check"]["result"], "failure")
        self.assertTrue(view["verification_required"])

    def test_do_not_repeat_an_unrelated_or_replaced_failure(self):
        for key, value in dict(ticket="other", project="other", candidate="replacement", run="new",
                               state="running", passed=True).items():
            self.c.put("proof", "rejected", dict(self.proof, **{key: value}))
            self.assertNotIn("earlier_failure", self.view()["checkpoint"])

    def test_missing_historic_brief_does_not_block_the_replacement(self):
        artifact = self.c.home / "artifacts" / self.context
        artifact.write_bytes(b"changed")
        for exists in (True, False):
            if not exists:
                artifact.unlink()
            history = self.view()["checkpoint"]
            self.assertTrue(history["prior_context_unavailable"])
            self.assertTrue(history["verification_required"])
            self.assertNotIn("earlier_failure", history)

    def test_old_context_cannot_substitute_a_different_ticket_or_turn_notes_into_proof(self):
        for brief in ({"work": {"id": "other"}, "prior_failure": self.old["prior_failure"]},
                      {"work": {"id": "deals"}, "prior_failure": {"candidate": ["rejected"]}},
                      {"work": {"id": "deals"}}, {"notes": "private note"}):
            ctx = self.c.blob(canonical(brief).encode())
            self.c.put("checkpoint", "draft", dict(self.saved, context=ctx))
            self.c.put("attempt", "old", dict(self.attempt, context=ctx))
            history = self.view()["checkpoint"]
            self.assertNotIn("earlier_failure", history)
            self.assertNotIn("private", json.dumps(history))
