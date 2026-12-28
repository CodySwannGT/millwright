"""Provider-shaped transcripts exercise the production reducer, cursor, CLI, signatures and controller."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from helper import ROOT, Factory
from test_control import git, repo

sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "engine")]
import ci_collect
import ci_token
from core import Context, Error
from factory_common import Invalid
import github_actions
import metric_ci

HEAD = "a" * 40
PRIVATE = "private placeholder"
REPO = {"id": 37, "full_name": "Sample/Garden"}


def timestamp(n):
    return datetime.fromtimestamp(n, timezone.utc).isoformat()


def job(idx, at, attempt=1, result="success", **kw):
    return dict(
        dict(
            id=idx,
            status="completed",
            run_id=98,
            run_attempt=attempt,
            head_sha=HEAD,
            labels=[PRIVATE],
            name=PRIVATE,
            steps=[PRIVATE],
            created_at=timestamp(at),
            started_at=timestamp(at + 3),
            completed_at=timestamp(at + 13),
            conclusion=result,
        ),
        **kw,
    )


def unassigned(at):
    return job(42, at, result="cancelled", started_at=timestamp(at), completed_at=timestamp(at + 902),
               runner_id=0, runner_group_id=0, runner_name="", runner_group_name="", steps=[])


class Metadata:
    def __init__(self):
        start = int(time.time()) - 120
        self.items = [
            dict(
                id=98,
                repository=REPO,
                workflow_id=4,
                head_sha=HEAD,
                run_attempt=2,
                created_at=timestamp(start),
                status="completed",
            )
        ]
        self.pages = {
            1: [job(11, start, result="failure"), job(12, start + 2, result="skipped")],
            2: [job(21, start + 60, attempt=2)],
        }
        self.calls = []
        self.tag = '"test"'

    def __call__(self, url, tag):
        self.calls.append(url)
        if url == "":
            return REPO, None
        if url.startswith("/actions/runs?"):
            if tag == self.tag:
                return None, tag
            return dict(total_count=len(self.items), workflow_runs=self.items), self.tag
        attempt = int(url.split("/attempts/")[1].split("/")[0])
        page = int(url.split("page=")[-1])
        rows = self.pages[attempt]
        return dict(total_count=len(rows), jobs=rows[(page - 1) * 100 : page * 100]), None


class Collector(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = self.enterContext(patch.dict(os.environ, MW_OPERATOR_HOME=str(self.root / "operator")))
        self.api = Metadata()
        self.args = SimpleNamespace(
            project="garden",
            repository="Sample/Garden",
            repository_id=37,
            days=7,
            record=False,
            rescan=False,
            sign_key=None,
            producer=None,
            outbox=None,
            requests=20,
        )

    def setup_factory(self):
        f = Factory()
        self.addCleanup(f.close)
        src = f.home / "checkout"
        repo(src, {"readme": "sample"})
        url = "https://github.com/Sample/Garden.git"
        git(src, "remote", "add", "origin", url)
        source = dict(
            id=37,
            url=url,
            repo="Sample/Garden",
            private=True,
            branch="main",
            commit=git(src, "rev-parse", "HEAD"),
        )
        f(
            "project.adopt",
            id="garden",
            repos={"web": str(src)},
            dependencies=dict(schema=1, sources=dict(web=source), relationships={}),
            policy={"static_only": True},
        )
        os.environ["MW_HOME"] = str(f.home)
        return f

    def signing(self):
        self.args.sign_key = self.root / "signer.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "ed25519", "-out", self.args.sign_key], check=True
        )
        self.args.sign_key.chmod(0o600)
        self.args.outbox = self.root / "outbox"
        self.args.outbox.mkdir(mode=0o700)
        self.args.producer = "garden-ci"
        return subprocess.check_output(["openssl", "pkey", "-in", self.args.sign_key, "-pubout"], text=True)

    def test_wait_is_not_runner_time_without_assignment(self):
        raw = unassigned(int(time.time()) - 1000)

        def measure(item):
            rows = metric_ci.actions("garden", 37, 98, 1, HEAD, [item])
            self.assertNotIn(PRIVATE, json.dumps(rows))
            return {r["metric"]: r["amount"] for r in rows}

        self.assertEqual(measure(raw), {"ci.job": 1, "ci.retry": 0, "ci.queue_seconds": 902,
                                       "ci.job_seconds": 0, "ci.span_seconds": 902})
        for key, value in (("runner_id", 83), ("runner_id", False), ("runner_group_id", None),
                           ("runner_name", PRIVATE), ("runner_group_name", PRIVATE), ("steps", [PRIVATE]),
                           ("steps", None), ("conclusion", "failure")):
            with self.subTest(key=key, value=value):
                result = measure({**raw, key: value})
                self.assertEqual([result["ci.queue_seconds"], result["ci.job_seconds"]], [0, 902])
        self.assertIsNone(measure(dict(raw, completed_at=None))["ci.job_seconds"])
        later = metric_ci.stamp(raw["created_at"]) + 400
        self.assertEqual(measure(dict(raw, started_at=timestamp(later)))["ci.job_seconds"], 502)

    def test_signed_rescan_corrects_only_matching_unassigned_timing(self):
        f = self.setup_factory()
        raw = unassigned(int(time.time()) - 1000)
        self.api.items[0]["run_attempt"] = 1
        self.api.pages[1] = [raw]
        legacy = {k: v for k, v in raw.items() if k != "runner_id"}
        original = metric_ci.actions("garden", 37, 98, 1, HEAD, [legacy], 4)
        fresh = metric_ci.actions("garden", 37, 98, 1, HEAD, [raw], 4)
        which = {"project": "garden", "source": "github-actions"}
        self.assertEqual(f("metrics.record", **which, events=original)["accepted"], 5)
        changed = next(x for x in fresh if x["metric"] == "ci.queue_seconds")
        for stale in [dict(changed, amount=7), dict(changed, tags=dict(changed["tags"], proof="a" * 64))]:
            self.assertEqual(f.fail("metrics.record", **which, events=[stale]), "metric_conflict")
        public = self.signing()
        f("metrics.trust", **which, producer="garden-ci", public=public, repository_id=37, expected=0)
        self.assertTrue(ci_collect.collect(self.args, self.api)["complete"])
        page, = self.args.outbox.glob("*.json")
        self.assertNotIn(PRIVATE, page.read_text())
        envelope = json.loads(page.read_text())
        self.assertEqual(f("metrics.import", project="garden", envelope=envelope)["accepted"], 2)
        self.assertEqual(f("metrics.record", **which, events=fresh)["duplicates"], 5)
        self.assertEqual(f.fail("metrics.record", **which, events=original), "metric_conflict")
        for metric, seconds in [("ci.job_seconds", 0), ("ci.queue_seconds", 902)]:
            query = f("metrics.query", project="garden", metric=metric)
            self.assertEqual(query["stats"]["total"], seconds)
            self.assertEqual(query["stats"]["observed"], 1)
            sample, = query["samples"]
            self.assertEqual(sample["revision"], 2)

    def test_partial_rerun_does_not_bill_carried_results_twice(self):
        at = int(time.time()) - 60
        current = job(21, at, attempt=2)
        prior = job(22, at-86400, attempt=2, created_at=timestamp(at))
        skipped = job(23, at-1, attempt=2, result="skipped", created_at=timestamp(at+20))
        rows = metric_ci.actions("garden", 37, 98, 2, HEAD, [current, prior, skipped])
        def values(name):
            return [r["amount"] for r in rows if r["metric"] == name]
        self.assertEqual(values("ci.job_seconds"), [10])
        self.assertEqual(values("ci.queue_seconds"), [3])
        self.assertEqual(values("ci.span_seconds"), [13])
        self.assertEqual(values("ci.retry"), [1])
        self.assertEqual(values("ci.job"), [1, 1, 1])
        self.assertFalse(values("ci.first_failure_seconds"))

    def test_signed_retry_cursor_repeated_and_out_of_order_import(self):
        f = self.setup_factory()
        public = self.signing()
        f(
            "metrics.trust",
            project="garden",
            producer="garden-ci",
            source="github-actions",
            public=public,
            repository_id=37,
            expected=0,
        )
        self.args.requests = 3
        first = ci_collect.collect(self.args, self.api)
        self.assertFalse(first["complete"])
        self.assertTrue(first["pending"])
        self.assertEqual((first["attempts"], first["requests"]), (1, 3))
        last = ci_collect.collect(self.args, self.api)
        self.assertEqual((last["requests"], last["attempts"], last["complete"]), (1, 2, True))
        self.assertEqual(sum("/attempts/1/" in u for u in self.api.calls), 1)
        self.assertFalse(any("/logs" in u for u in self.api.calls))
        again = ci_collect.collect(self.args, self.api)
        self.assertEqual((again["events"], again["requests"]), (0, 1))
        pages = []
        for p in sorted(self.args.outbox.glob("*.json")):
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(PRIVATE, p.read_text())
            pages.append(json.loads(p.read_text()))
        self.assertEqual(len(pages), again["sequence"])
        self.assertEqual(len(pages), 3)
        failure = f.rpc(dict(op="metrics.import", args=dict(project="garden", envelope=pages[1])))
        self.assertEqual(failure["reason"], "metric_sequence")
        for page in pages:
            f("metrics.import", project="garden", envelope=page)
        self.assertEqual(f("metrics.import", project="garden", envelope=pages[-1])["accepted"], 0)
        query = f("metrics.query", project="garden", metric="ci.job_seconds", scope="client")
        self.assertEqual((query["stats"]["observed"], query["stats"]["total"]), (2, 20))
        self.assertEqual(
            f("metrics.query", project="garden", metric="ci.retry", scope="client")["stats"]["total"], 1
        )
        self.assertEqual(f("metrics.query", project="garden", metric="ci.job")["stats"]["observed"], 3)
        pages[0]["payload"]["repository_id"] = 123
        self.assertFalse(
            f.rpc(dict(op="metrics.import", args=dict(project="garden", envelope=pages[0])))["ok"]
        )

    def test_operator_coverage_and_pagination(self):
        f = self.setup_factory()
        self.assertTrue(ci_collect.collect(self.args, self.api)["complete"])
        self.assertEqual(f("list", kind="metric_batch"), [])
        self.args.record = True
        rows = self.api.pages[2]
        self.api.pages[2] = [dict(rows[0], id=500 + i) for i in range(183)]
        self.assertTrue(ci_collect.collect(self.args, self.api)["complete"])
        meas = f("metrics.query", project="garden", metric="ci.job_seconds")
        self.assertEqual(meas["stats"]["observed"], 184)
        self.assertEqual(meas["stats"]["total"], 1840)
        self.assertEqual(f("metrics.query", project="garden", metric="ci.queue_seconds")["stats"]["p50"], 3)
        self.assertEqual(f("metrics.query", project="garden", metric="ci.span_seconds")["stats"]["total"], 26)
        self.api.tag = '"new"'
        self.api.items[0].update(status="in_progress", run_attempt=3)
        self.assertFalse(ci_collect.collect(self.args, self.api)["complete"])
        self.api.items[0].update(status="completed")
        self.api.pages[3] = [dict(rows[0], id=2001, run_attempt=3, conclusion="cancelled", started_at=None)]
        for i in range(2):
            result = ci_collect.collect(self.args, self.api)
            self.assertFalse(result["complete"])
            self.assertEqual(result["missing"], 2)
        self.assertEqual(f("metrics.query", project="garden", metric="ci.job")["stats"]["total"], 186)
        self.args.repository_id = 4
        with self.assertRaisesRegex(Invalid, "enrolled_github"):
            ci_collect.collect(self.args, self.api)

    def test_scope_quota_and_persisted_privacy(self):
        self.signing()
        self.api.pages[1][0]["head_sha"] = "b" * 40
        with self.assertRaisesRegex(Error, "ci_job_scope"):
            ci_collect.collect(self.args, self.api)
        self.assertFalse(list(self.args.outbox.glob("*")))
        files = list((self.root / "operator").rglob("*.json"))
        for file in files:
            self.assertNotIn(PRIVATE, file.read_text())
        with patch.object(ci_collect, "DAILY_LIMIT", 3):
            self.args.requests = 3
            with self.assertRaisesRegex(Invalid, "budget"):
                ci_collect.collect(self.args, self.api)

    def test_missing_attempt_does_not_block_later_attempts(self):
        self.signing()
        self.api.pages[1] = []
        result = ci_collect.collect(self.args, self.api)
        self.assertFalse(result["complete"])
        self.assertEqual((result["attempts"], result["missing"]), (2, 1))
        (page,) = self.args.outbox.glob("*.json")
        events = json.loads(page.read_text())["payload"]["events"]
        self.assertTrue(events)
        self.assertEqual({f["tags"]["attempt"] for f in events}, {"2"})

    def test_retry_after_outbox_write_and_interrupted_cursor(self):
        self.signing()
        original = ci_collect.save

        def interrupt(path, data):
            if path.parent != self.args.outbox and list(self.args.outbox.glob("*.json")):
                raise OSError("simulated interrupted checkpoint")
            original(path, data)

        with patch.object(ci_collect, "save", interrupt), self.assertRaises(OSError):
            ci_collect.collect(self.args, self.api)
        (saved,) = self.args.outbox.glob("*.json")
        first = saved.read_bytes()
        result = ci_collect.collect(self.args, self.api)
        self.assertEqual(saved.read_bytes(), first)
        self.assertEqual((result["sequence"], result["events"]), (2, 0))
        self.assertEqual(sum("/attempts/" in url for url in self.api.calls), 2)

    def test_signer_restricts_token_to_one_repo_and_read_only(self):
        key = self.root / "app.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", key],
            check=True,
            capture_output=True,
        )
        install = dict(
            id=74,
            account=dict(login="Sample", id=71),
            app_id=773,
            suspended_at=None,
            repository_selection="selected",
            permissions=dict(actions="read", administration="write"),
        )
        result = dict(
            permissions=dict(actions="read"),
            repository_selection="selected",
            token="private-token",
            expires_at=timestamp(int(time.time()) + 3500),
            repositories=[dict(REPO, owner=install["account"])],
        )
        spec = dict(
            app_id=773, repository="Sample/Garden", repository_id=37, installation_id=74, private_key=str(key)
        )

        def api(path, jwt, body=None):
            if path == "/repos/Sample/Garden/installation":
                self.assertIsNone(body)
                return install
            self.assertEqual(path, "/app/installations/74/access_tokens")
            self.assertEqual(body, dict(repository_ids=[37], permissions={"actions": "read"}))
            return result

        self.assertEqual(ci_token.issue(spec, key.read_bytes(), api)["permissions"], {"actions": "read"})
        result["permissions"]["administration"] = "write"
        with self.assertRaises(Invalid):
            ci_token.issue(spec, key.read_bytes(), api)


class Review(unittest.TestCase):
    def setUp(self):
        self.at = int(time.time()) - 100
        self.pr = dict(
            draft=False,
            state="open",
            user={"id": 17},
            number=5,
            id=51,
            created_at=timestamp(self.at),
            updated_at=timestamp(self.at + 77),
            head={"sha": HEAD},
            base={"repo": {"id": 37}},
        )
        self.timeline = [
            dict(id=1, event="ready_for_review", created_at=timestamp(self.at + 5)),
            dict(id=2, event="review_requested", created_at=timestamp(self.at + 35)),
        ]
        self.reviews = [
            dict(
                id=1,
                user=dict(id=73, type="User"),
                state="CHANGES_REQUESTED",
                commit_id="d" * 40,
                submitted_at=timestamp(self.at + 20),
                body=PRIVATE,
            ),
            dict(
                id=2,
                user=dict(id=43, type="Bot"),
                state="APPROVED",
                commit_id=HEAD,
                submitted_at=timestamp(self.at + 45),
                body=PRIVATE,
            ),
        ]

    def test_rounds_author_wait_and_no_imputed_time(self):
        checks = [dict(id=42, status="completed", head_sha=HEAD, conclusion="skipped", name="bot")]
        self.reviews.extend(
            [
                dict(id=3, state="PENDING"),
                dict(id=4, state="DISMISSED"),
                dict(self.reviews[0], id=5, user=dict(id=17)),
            ]
        )
        self.pr.update(merged_at=timestamp(self.at + 65), state="closed")
        rows, info = metric_ci.review("garden", 37, self.pr, self.timeline, self.reviews, checks)
        self.assertEqual(info["ignored"], 3)
        self.assertEqual([e["amount"] for e in rows if e["metric"] == "review.wait_seconds"], [15, 10])
        self.assertEqual([e["amount"] for e in rows if e["metric"] == "review.author_seconds"], [15])
        self.assertEqual([e["amount"] for e in rows if e["metric"] == "review.approval_seconds"], [40])
        self.assertEqual([e["amount"] for e in rows if e["metric"] == "review.merge_seconds"], [20])
        self.assertEqual(
            [e["tags"]["actor"] for e in rows if e["metric"] == "review.decision"], ["user", "bot"]
        )
        self.assertNotIn(PRIVATE, json.dumps(rows))
        self.pr.update(merged_at=None, state="open")
        observations, info = metric_ci.review("garden", 37, self.pr, self.timeline, [], checks)
        self.assertEqual(observations, [])
        self.assertGreaterEqual(info["open_seconds"], 95)
        self.assertIsNone(info["author_seconds"])

    def test_recording_explicitly_rechecks_head(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        c = Context(home / "controller", "test", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        c.put("project", "garden", {})
        c.put("github_app", "app", dict(enabled=True, actions=["checks"], project="garden", repository_id=37))
        flip = []

        def provider(c, app, method, path, permissions):
            self.assertEqual(method, "GET")
            self.assertEqual(list(permissions.values()), ["read"])
            if path == "/pulls/5":
                return dict(self.pr, head=dict(sha=flip.pop(0))) if flip else self.pr
            if "timeline" in path:
                return self.timeline
            if "reviews" in path:
                return self.reviews
            self.assertIn("check-runs", path)
            return dict(total_count=0, check_runs=[])

        self.enterContext(patch.object(github_actions.github_app, "api", provider))
        preview = c.call("github.observe", dict(id="app", number=5))
        self.assertFalse(preview["recorded"])
        self.assertEqual(c.all("metric_batch"), [])
        flip.extend([HEAD, "e" * 40])
        with self.assertRaisesRegex(Error, "github_changed"):
            c.call("github.observe", dict(id="app", number=5, record=True))
        self.assertEqual(c.all("metric_batch"), [])
        posted = c.call("github.observe", dict(id="app", number=5, record=True))
        self.assertTrue(posted["recorded"])
        self.assertEqual(posted["receipts"][0]["accepted"], len(self.reviews) * 2 + 2)
        c.commit()
        duplicate = c.call("github.observe", dict(id="app", number=5, record=True))
        self.assertEqual(duplicate["receipts"][0]["accepted"], 0)

        c.commit()

        def approvals():
            return c.call("metrics.query", dict(project="garden", metric="review.approval_seconds"))

        self.assertEqual(approvals()["stats"]["count"], 1)
        self.reviews[-1]["state"] = "DISMISSED"
        c.call("github.observe", dict(id="app", number=5, record=True))
        c.commit()
        self.assertEqual(approvals()["stats"]["count"], 0)
        self.reviews.append(
            dict(self.reviews[-1], state="APPROVED", id=7, submitted_at=timestamp(self.at + 52))
        )
        c.call("github.observe", dict(id="app", number=5, record=True))
        c.commit()
        self.assertEqual(approvals()["stats"]["count"], 1)
        self.assertEqual(approvals()["samples"][0]["tags"]["review_id"], "7")
