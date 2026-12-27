"""Local receiver enforces credentials, handles pagination and persists accepted effects independently."""

import hmac
import json
import os
import secrets
import subprocess
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helper import BIN, Factory


class Routes(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.uuid = self.f("setup")["uuid"]
        self.f("project.create", id="east")
        self.secret = secrets.token_hex(20)
        self.path = self.f.home.parent / ("mw-" + secrets.token_hex(16))
        self.path.touch(mode=0o600)
        self.path.write_text(self.secret)
        self.addCleanup(self.path.unlink)
        self.requests = []
        self.issues = []
        self.pages = False
        self.broken = False
        self.received = threading.Event()
        self.release = threading.Event()
        owner = self

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n)) if n else {}
                if (
                    self.headers.get("Authorization") != "Bearer " + owner.secret
                    and "/bot" + owner.secret + "/" not in self.path
                ):
                    self.send_error(401)
                    return
                path = self.path.replace(owner.secret, "[redacted]")
                owner.requests.append((self.command, path, body))
                result = {"id": "r1"}
                if path.endswith("/issues"):
                    owner.issues.append(
                        dict(
                            number=len(owner.issues) + 1,
                            title=body["title"],
                            body=body["body"],
                            state="open",
                            updated_at="2026-12-10",
                        )
                    )
                    if body["title"] == "Crash boundary":
                        owner.received.set()
                        owner.release.wait(10)
                elif "/issues?" in path:
                    if owner.pages and "page=2" in path:
                        if owner.broken:
                            self.send_error(503)
                            return
                        result = []
                    else:
                        result = owner.issues
                elif path == "/graphql":
                    if "mutation" in body["query"]:
                        result = {"data": {"issueCreate": {"success": True, "issue": {"id": "lin1"}}}}
                    else:
                        result = {
                            "data": {
                                "team": {
                                    "issues": {
                                        "nodes": [
                                            dict(
                                                id="lin1",
                                                updatedAt="5",
                                                title="correction",
                                                state={"type": "started"},
                                                priority=2,
                                            )
                                        ],
                                        "pageInfo": {"hasNextPage": False},
                                    }
                                }
                            }
                        }
                elif path == "/rest/api/3/search/jql":
                    result = {
                        "issues": [
                            dict(
                                key="T-1",
                                fields=dict(
                                    summary="work", updated="3", status=dict(statusCategory=dict(key="new"))
                                ),
                            )
                        ],
                        "isLast": True,
                    }
                elif path.startswith("/bot"):
                    result = dict(ok=True, result=dict(message_id=123))
                elif path.startswith("/api/"):
                    result = dict(ok=True, ts="11.2")
                elif path.startswith("/events"):
                    result = {"events": owner.events}
                self.send_response(200)
                self.end_headers()
                try:
                    self.wfile.write(json.dumps(result).encode())
                except BrokenPipeError:
                    pass

            do_GET = do_POST

        server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"

    def route(self, name, actions, **kw):
        provider = kw.pop("provider", name)
        args = dict(
            id=name,
            provider=provider,
            actions=actions,
            origin=self.origin,
            project="east",
            credential="auth" + name,
            signing="sig" + name,
            target=kw.pop("target", "team/project" if provider == "github" else "group"),
            members={"alice": "director"},
            channel="public",
            **kw,
        )
        for field, action in [("credential", "integration:"), ("signing", "intake:")]:
            self.f(
                "credential.grant",
                ref=args[field],
                file=str(self.path),
                project="east",
                action=action + name,
                actors=["owner"],
                expires=int(time.time() + 600),
            )
        self.assertFalse(self.f("integrations.plan", **args)["enabled"])
        return self.f("integrations.configure", **args, consent=True)

    def signed(self, route, payload, **kw):
        e = dict(
            instance=self.uuid,
            project="east",
            route=route,
            id=secrets.token_hex(8),
            at=int(time.time()),
            payload=payload,
        )
        e.update(kw)
        return dict(
            route=route,
            envelope=e,
            signature=hmac.digest(
                self.secret.encode(), json.dumps(e, sort_keys=True, separators=(",", ":")).encode(), "sha256"
            ).hex(),
        )

    def test_providers(self):
        for p in ["github", "linear", "jira"]:
            self.route(
                p,
                ["sync", "issue", "pr", "review", "actions", "deployment", "check"],
                cost="zero",
                nonproduction="dev",
            )
            x = self.f("integrations.send", route=p, action="issue", key="one", body=dict(title="request"))
            self.assertEqual(x["state"], "delivered", x)
            self.assertTrue(self.f("integrations.sync", id=p)["complete"])
        self.assertEqual(len(self.f("list", kind="ticket")), 3)
        for action, body in dict(
            pr=dict(title="feature", head="feature", base="main", body="Tested"),
            review=dict(number=3, sha="a" * 40, body="inspected"),
            check=dict(sha="a" * 40, conclusion="success"),
            deployment=dict(sha="a" * 40, environment="dev"),
            actions=dict(workflow="check.yml", ref="main"),
        ).items():
            result = self.f("integrations.send", route="github", action=action, key="one", body=body)
            self.assertEqual(result["state"], "delivered")
        self.assertEqual(
            [req[1].split("/")[-1] for req in self.requests[-5:]],
            ["pulls", "reviews", "check-runs", "deployments", "dispatches"],
        )
        self.assertEqual(
            self.f.fail(
                "integrations.send",
                route="github",
                action="deployment",
                key="other",
                body=dict(sha="a" * 40, environment="prod"),
            ),
            "target",
        )

    def test_crash_after_receipt(self):
        f = self.f
        self.route("github", ["issue", "sync"])
        args = dict(route="github", key="stable", action="issue", body=dict(title="Crash boundary"))
        proc = subprocess.Popen(
            [BIN, "integrations.send", json.dumps(args)],
            env=dict(os.environ, MW_HOME=str(f.home)),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
        )
        try:
            self.assertTrue(self.received.wait(10))
        finally:
            import signal

            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            self.release.set()
        effect = f("integrations.send", **args)
        self.assertEqual(effect["state"], "uncertain")
        ack = f("effects.reconcile", effect=effect["id"])
        self.assertEqual(ack["state"], "delivered")
        self.assertEqual(f("integrations.send", **args), ack)
        self.assertEqual(len(self.issues), 1)
        self.assertEqual(
            f.fail("integrations.send", **dict(args, body={"title": "changed"})), "effect_conflict"
        )

    def test_hosted_intake(self):
        f = self.f
        params = dict(id="public", project="east", provider="github", target="team/project",
                      actions=["sync"], origin="https://api.github.com", auth="public", hosted=True)
        self.assertFalse(f("integrations.plan", **params)["enabled"])
        for override in (dict(actions=["sync", "issue"]), dict(origin=self.origin), dict(credential="private")):
            self.assertEqual(f.fail("integrations.plan", **dict(params, **override)), "public_read_only")
        self.route("github", ["sync"], hosted=True)
        self.route("sentry", ["intake"], creator="tracker")
        self.route("slack", ["chat"])
        alert = self.signed("sentry", dict(action="created", data=dict(issue=dict(id=1)), external="github/42"))
        early = f("signals.accept", **alert)
        self.assertEqual(early["disposition"], "pending sync")
        chat = dict(op="submit", channel="public", user="alice", title="Checkout")
        self.assertEqual(f.fail("chat.receive", **self.signed("slack", chat)), "hosted_issue_required")
        chat["external"] = "github/42"
        self.assertEqual(f.fail("chat.receive", **self.signed("slack", chat)), "pending_sync")
        self.assertFalse(f("list", kind="ticket"))
        self.issues = [dict(number=42, title="Checkout", state="open", updated_at="2026-12-13")]
        for _ in range(2):
            self.assertTrue(f("integrations.sync", id="github")["complete"])
        reply = f("chat.receive", **self.signed("slack", chat))
        self.assertTrue(reply["linked"])
        self.assertEqual(f("signals.accept", **alert)["ticket"], reply["ticket"])
        self.assertEqual(len(f("list", kind="ticket")), 1)
        self.assertIn("authorization", f("explain", ticket=reply["ticket"])["reasons"])
        new = f("signals.accept", **self.signed("sentry", dict(action="created",
                data=dict(issue=dict(id=2)), trace="later", external="github/42")))
        report = f("ticket.refine", ticket=reply["ticket"])["investigation"]
        self.assertEqual([row["id"] for row in report["signals"]], [new["id"], early["id"]])
        self.assertEqual(report["source"]["external"], "github/42")
        self.assertEqual(report["source"]["tracker_revision"], "2026-12-13")
        self.assertFalse(f("status", ticket=reply["ticket"])["authorized"])

    def test_imported_alerts_do_not_hide_conflicts_behind_repeats(self):
        f = self.f
        self.route("github", ["sync"], hosted=True)
        self.route("sentry", ["intake"], creator="tracker")
        current = f("record", kind="project", id="east")
        first, second = "Publish weekday hours", "Publish holiday hours"

        def policy(revision, other):
            rules = [dict(match=dict(route="sentry", service="guide", metric=k), outcome=v)
                     for k, v in (("regular", first), ("special", other))]
            review = dict(bindings={first: ["hours"], second: ["hours"]}, signals=rules)
            f("project.policy", project="east", expected=revision,
              policy=dict(review=review, checks=[dict(id="hours", argv=["python3", "hours.py"])]))

        def alert(i, metric):
            payload = dict(action="created", external="github/42", service="guide", metric=metric,
                           data=dict(issue=dict(id=i)), body="private report description")
            event = self.signed("sentry", payload)
            result = f("signals.accept", **event)
            self.assertEqual(f("signals.accept", **event), result)
            return result["id"]

        policy(current["rev"], second)
        early = alert(1, "special")
        self.issues = [dict(number=42, title="Guide", state="open", updated_at="2026-12-13")]
        self.assertTrue(f("integrations.sync", id="github")["complete"])
        ticket, = f("list", kind="ticket")

        def brief():
            return f("ticket.refine", ticket=ticket["id"])["investigation"]

        self.assertEqual(brief()["proposal"]["acceptance"], [second])
        for i in range(2, 12):
            latest = alert(i, "regular")
        report = brief()
        self.assertFalse(report["proposal"])
        self.assertEqual(report["linked"], dict(visible=8, more=True, mapping="conflict"))
        self.assertEqual(report["signals"][0]["id"], latest)
        self.assertIn(early, [row["id"] for row in report["signals"]])
        self.assertNotIn("private report description", json.dumps(report))
        policy(f("record", kind="project", id="east")["rev"], first)
        self.assertEqual(brief()["proposal"]["acceptance"], [first])
        for i in range(12, 20):
            alert(i, "other-" + str(i))
        alert(20, "regular")
        truncated = brief()
        self.assertTrue(truncated["ready"])
        self.assertEqual(truncated["linked"], dict(visible=8, more=True, mapping="unique"))
        self.assertEqual(len(truncated["signals"]), 8)
        self.assertEqual(truncated["proposal"]["acceptance"], [first])
        policy(f("record", kind="project", id="east")["rev"], second)
        final = brief()
        self.assertEqual(final["linked"]["mapping"], "conflict")
        self.assertIn(early, [row["id"] for row in final["signals"]])
        self.assertFalse(final["proposal"])
        self.assertFalse(f("status", ticket=ticket["id"])["authorized"])
        self.assertFalse(f("list", kind="reservation"))

    def test_hosted(self):
        self.route("github", ["sync"], hosted=True)
        self.pages = True
        self.broken = True
        self.issues = [
            dict(number=i, title=f"ticket {i}", state="open", updated_at="2025") for i in range(100)
        ]
        self.assertFalse(self.f("integrations.sync", id="github")["complete"])
        self.assertFalse(self.f("list", kind="ticket"))
        self.broken = False
        self.assertEqual(self.f("integrations.sync", id="github")["count"], 100)
        t = self.f("list", kind="ticket")[0]
        self.f("ticket.hold", ticket=t["id"], expected=t["rev"], hold=True)
        self.issues[0].update(state="closed", updated_at="2026")
        self.f("integrations.sync", id="github")
        self.assertTrue(self.f("status", ticket=t["id"])["hold"])
        self.assertIn("external_closed", self.f("explain", ticket=t["id"])["reasons"])
        self.f("credential.revoke", ref="authgithub")
        self.assertFalse(self.f("integrations.sync", id="github")["complete"])

    def test_mappings(self):
        f = self.f
        cases = dict(
            cloudwatch=dict(detail=dict(alarmName="load", state=dict(value="ALARM"))),
            datadog=dict(alert_id=456, transition="Triggered"),
            newrelic=dict(issueId="slow", state="ACTIVATED"),
            dynatrace=dict(problemId=10, status="OPEN"),
            posthog=dict(event="checkout"),
            sentry=dict(data=dict(issue=dict(id="777")), action="created"),
            github=dict(
                repository=dict(full_name="team/project"),
                check_run=dict(id=1, head_sha="b" * 40, conclusion="failure"),
            ),
        )
        for name, payload in cases.items():
            self.route(name, ["intake"])
            args = self.signed(name, dict(payload, group="one", service="web", release="v2"))
            signal = f("signals.accept", **args)
            self.assertEqual(signal["disposition"], "episode" if name != "posthog" else "observation")
            self.assertEqual(f("signals.accept", **args), signal)
            self.assertEqual(f.fail("signals.accept", **dict(args, signature="bad")), "signature")
        self.assertEqual(len(f("list", kind="ticket")), 1)
        self.assertEqual(
            f.fail("signals.accept", **self.signed("sentry", {}, project="west")), "wrong_project"
        )
        self.assertEqual(f("signals.accept", **self.signed("sentry", {}))["state"], "poison")
        self.route("generic", ["relay"])
        self.events = [
            self.signed("generic", dict(subject="api", state="resolved"), at=20, sequence=1),
            self.signed("generic", dict(subject="api", state="alarm"), at=10, sequence=2),
        ]
        self.assertEqual(f("integrations.sync", id="generic")["cursor"], 2)
        self.assertTrue(f("list", kind="episode")[-1]["recovered"])
        self.events = [self.signed("generic", {}, sequence=4)]
        self.assertEqual(f("integrations.sync", id="generic")["reason"], "cursor_gap")
        storm = [
            dict(id=str(i), payload=dict(subject="load", state="alarm", metric="latency", value=i))
            for i in range(1000)
        ]
        self.assertEqual(len(f("signals.batch", project="east", events=storm)), 1000)
        self.assertEqual(f("list", kind="episode")[-1]["count"], 1000)

    def test_chat(self):
        t = self.f("ticket.submit", project="east", title="Question")
        q = self.f(
            "decision.ask",
            project="east",
            tickets=[t["id"]],
            scope="here",
            rule="r",
            fields=["x"],
            audience=["director"],
            question="Which?",
            options=[1, 2],
            recommendation="one",
            evidence=["observed"],
        )
        for p in ("slack", "teams", "telegram"):
            self.route(p, ["chat", "notify"])
            a = dict(route=p, question=q["id"], thread="567")
            effect = self.f("chat.notify", **a)
            self.assertEqual(effect["state"], "delivered")
            self.assertEqual(self.f("chat.notify", **a), effect)
            for command in ("submit", "status", "research", "draft"):
                x = dict(
                    op=command,
                    ticket=t["id"],
                    title="plan",
                    requirements=["test"],
                    query="policy",
                    channel="public",
                    user="alice",
                )
                self.f("chat.receive", **self.signed(p, x))
        self.assertEqual(len(self.requests), 3)
        answer = dict(
            op="answer", question=q["id"], expected=q["rev"], answer={"x": 1}, channel="public", user="alice"
        )
        for denied in (dict(user="unknown"), dict(channel="bad"), dict(op="run")):
            self.assertIn(
                self.f.fail("chat.receive", **self.signed("teams", dict(answer, **denied))),
                ["audience", "denied"],
            )
        args = self.signed("teams", answer)
        self.assertTrue(self.f("chat.receive", **args)["accepted"])
        self.assertEqual(self.f.fail("chat.receive", **args), "replay")
        self.assertEqual(self.f.fail("chat.receive", **self.signed("slack", answer)), "decision_denied")
        self.assertNotIn(self.secret.encode(), (self.f.home / "state.db").read_bytes())

    def test_digest(self):
        f = self.f
        self.route("slack", ["chat", "notify"], preference="digest", thread="101")
        f("ticket.submit", project="east", title="private subject")
        f("project.create", id="west")
        f("ticket.submit", project="west", title="other client")
        f("tick")
        f("ticket.submit", project="east", title="later")
        f("tick")
        self.assertEqual(len(self.requests), 1)
        message = self.requests[0][-1]
        self.assertEqual(message["thread_ts"], "101")
        self.assertNotIn("private", message["text"])
        self.assertNotIn("other", message["text"])
        self.assertEqual(f("list", kind="digest")[0]["counts"], {"submitted": 1})

    def test_reconcile_description(self):
        f = self.f
        self.route("github", ["sync"], hosted=True)
        self.issues = [dict(number=8, title="Clock", state="open", body="local", updated_at="1")]
        f("integrations.sync", id="github")
        t = f("list", kind="ticket")[0]
        approved = f("ticket.revise", ticket=t["id"], expected=t["rev"],
                     changes=dict(authorized=True, scope=["app/**"], acceptance=["Show local time"],
                                  verification={"Show local time": {"path": "app/index.html",
                                                                    "contains": "Local time"}}))
        self.assertTrue(approved["authorized"])
        self.issues[0].update(body=self.secret, updated_at="2")
        self.assertTrue(f("integrations.sync", id="github")["complete"])
        self.assertFalse(f("status", ticket=t["id"])["authorized"])
        self.assertNotIn(self.secret.encode(), (f.home / "state.db").read_bytes())
        chat = dict(op="evidence", ticket=t["id"], channel="public", user="alice")
        self.route("teams", ["chat"])
        self.assertEqual(f.fail("chat.receive", **self.signed("teams", chat)), "denied")
        self.route("slack", ["chat", "evidence"])
        self.assertFalse(f("chat.receive", **self.signed("slack", chat))["passed"])

    def test_relay_recovery(self):
        self.route("generic", ["relay"])
        f = self.f
        event = lambda i, body: self.signed("generic", body, sequence=i)
        first = event(1, dict(subject="outage", state="alarm"))
        second = event(2, {})
        third = event(3, dict(subject="outage", state="resolved"))
        self.events = [first, dict(second, signature="bad"), third]
        result = f("integrations.sync", id="generic")
        self.assertEqual((result["cursor"], result["reason"]), (1, "signature"))
        self.events = [first, second, third]
        result = f("integrations.sync", id="generic")
        self.assertEqual(result["cursor"], 3)
        self.assertEqual(len(result["quarantined"]), 1)
        self.assertEqual(f("integrations.sync", id="generic")["cursor"], 3)
        self.assertEqual(len(f("list", kind="relay_receipt")), 3)
        self.events = [event(2, dict(subject="replacement", state="alarm"))]
        self.assertEqual(f("integrations.sync", id="generic")["reason"], "sequence_conflict")

    def test_atomic_tracker_snapshot(self):
        self.route("github", ["sync"], hosted=True)
        self.issues = [dict(number=i, title="Task", state="open", updated_at="2") for i in (1, 2)]
        f = self.f
        f("integrations.sync", id="github")
        before = f("list", kind="ticket")
        self.issues[0].update(title="Changed", updated_at="3")
        self.issues[1].update(updated_at="1")
        self.assertFalse(f("integrations.sync", id="github")["complete"])
        self.assertEqual(f("list", kind="ticket"), before)
        self.issues[1].update(updated_at="3")
        self.assertTrue(f("integrations.sync", id="github")["complete"])
        f("integrations.remove", id="github", expected=1)
        self.assertIn("tracker_incomplete", f("explain", ticket=before[0]["id"])["reasons"])

    def test_thread_outage_and_fallback(self):
        f = self.f
        def ask(rule):
            t = f("ticket.submit", project="east", title="Decide " + rule)
            q = f("decision.ask", project="east", rule=rule, tickets=[t["id"]], scope="office",
                  fields=["hours"], question="Which cutoff?", options=[12, 24], recommendation="12",
                  audience=["director", "owner"], evidence=["terms"])
            return t["id"], q

        ticket, q = ask("notice")
        other, hidden = ask("private")
        self.route("slack", ["chat", "notify", "evidence"], ticket=ticket, thread="81")
        self.route("teams", ["chat", "notify"], ticket=ticket, thread="15")
        f("credential.revoke", ref="authteams")
        f("tick")
        self.assertEqual([r["health"] for r in f("integrations.status") if r["route"]["id"] == "teams"],
                         ["credential_unavailable"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0][2]["thread_ts"], "81")
        self.assertIn(q["id"], self.requests[0][2]["text"])
        self.assertNotIn(hidden["id"], self.requests[0][2]["text"])
        def command(op, **data):
            return self.signed("slack", dict(channel="public", user="alice", thread="81", op=op, **data))
        with self.subTest("ticket fallback"):
            visible, = f("chat.receive", **command("questions", ticket=ticket))
            self.assertEqual(visible["question"], q["id"])
            self.assertFalse(f("chat.receive", **command("questions", ticket=other)))
            self.assertEqual(f.fail("chat.receive", **command("answer", question=hidden["id"], expected=1,
                                                             answer={"hours":12})), "scope")
            self.assertEqual(f.fail("chat.receive", **command("status", ticket=other)), "scope")
            self.assertEqual(f.fail("chat.receive", **command("research", query="which")), "scope")
            self.assertEqual(f.fail("chat.receive", **self.signed("slack", dict(op="status", user="alice",
                                    channel="public", thread="82", ticket=ticket))), "audience")
            f("decision.answer", question=q["id"], expected=visible["revision"], answer={"hours":24})
            self.assertEqual(f("context", ticket=ticket)["intent"][0]["answer"], {"hours":24})
            f("tick")
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(f("chat.receive", **command("evidence", ticket=ticket))["verdict"], "unavailable")
            self.assertEqual(f.fail("chat.receive", **command("answer", question=q["id"], expected=1,
                                                             answer={"hours":12})), "decision_denied")
        self.assertFalse(f("list", kind="release"))

    def test_unowned_and_uncertain(self):
        f = self.f
        self.route("github", ["intake"], source="checks")
        self.assertEqual(f.fail("integrations.plan", project="east", id="copy", provider="generic",
                                actions=["intake"], source="checks"), "duplicate_creator")
        payload = dict(repository=dict(full_name="team/project"),
                       check_run=dict(id=1, name="schema", head_sha="e"*40,
                                      pull_requests=[dict(number=15)], conclusion="failure"))
        result = f("signals.accept", **self.signed("github", payload))
        self.assertEqual((result["ownership"], result["pulls"]), ("unassigned", [15]))
        t = f("status", ticket=result["ticket"])
        self.assertFalse(t["authorized"])
        self.assertEqual(t["kind"], "triage")
        self.assertFalse(f("list", kind="gate"))
        event = dict(repository=payload["repository"], deployment=dict(id=102),
                     deployment_status=dict(id=681, state="uncertain"), release="unknown")
        uncertain = self.signed("github", event)
        incident = f("signals.accept", **uncertain)
        self.assertEqual(incident["deployment"], "102")
        self.assertEqual(incident, f("signals.accept", **uncertain))
        self.assertEqual(f("status", ticket=incident["ticket"])["kind"], "incident")
        self.assertFalse(f("list", kind="rollback"))
        f("integrations.remove", id="github", expected=1)
        self.assertEqual(f.fail("signals.accept", **self.signed("github", payload)), "disabled")

    def deployment(self, number, status, state, *, at, route="github", repo="team/project", created=None, **fields):
        observed = dict(id=status, state=state, **({"created_at": created} if created else {}))
        event = dict(repository=dict(full_name=repo), deployment=dict(id=number),
                     deployment_status=observed, **fields)
        delivery = self.signed(route, event, at=at)
        first = self.f("signals.accept", **delivery)
        self.assertEqual(first, self.f("signals.accept", **delivery))
        return first

    def test_deployment_status_uses_deployment_order_and_ignores_associated_check(self):
        self.route("github", ["intake"])
        check = dict(id=701, head_sha="b"*40, conclusion="success")
        failed = self.deployment(271, 88, "failure", at=20, check_run=check)
        self.assertEqual(failed["state"], "failure")
        self.assertNotIn("commit", failed)
        self.assertTrue(failed["ticket"])
        later = self.deployment(271, 89, "success", at=30, check_run=None)
        self.assertEqual(later["episode"], failed["episode"])
        record = self.f("record", kind="episode", id=failed["episode"])
        self.assertTrue(record["recovered"])
        self.assertEqual(record["count"], 2)
        self.assertFalse(self.f("status", ticket=failed["ticket"])["authorized"])
        self.assertEqual(len(self.f("list", kind="ticket")), 1)

    def test_recovery_precedes_the_delayed_opening_status(self):
        self.route("github", ["intake"])
        recovery = self.deployment(271, 89, "success", at=30)
        delayed = self.deployment(271, 88, "failure", at=20)
        self.assertEqual(recovery["episode"], delayed["episode"])
        record = self.f("record", kind="episode", id=recovery["episode"])
        self.assertTrue(record["recovered"])
        self.assertEqual(record["latest"], recovery["id"])
        self.assertFalse(self.f("list", kind="ticket"))

    def test_deployment_identity_preserves_repository_and_explicit_group(self):
        self.route("github", ["intake"])
        self.route("other", ["intake"], provider="github", target="team/other")
        second = dict(route="other", repo="team/other")
        failed = self.deployment(271, 88, "failure", at=20)
        other = self.deployment(271, 88, "success", at=30, **second)
        self.assertNotEqual(failed["episode"], other["episode"])
        self.assertFalse(self.f("record", kind="episode", id=failed["episode"])["recovered"])
        unknown = self.deployment(None, 271, "success", at=35)
        self.assertNotEqual(failed["episode"], unknown["episode"])
        self.assertEqual(unknown["deployment"], "271")
        a = self.deployment(272, 89, "failure", at=40, group="one")
        b = self.deployment(273, 90, "success", at=50, group="one", **second)
        self.assertEqual(a["episode"], b["episode"])
        # The other repository's success does not recover this repository's failure.
        self.assertFalse(self.f("record", kind="episode", id=a["episode"])["recovered"])
        self.deployment(272, 91, "success", at=60, group="one")
        self.assertTrue(self.f("record", kind="episode", id=a["episode"])["recovered"])

    def test_each_repository_in_a_group_keeps_its_own_deployment_order(self):
        # Gunner's replay: two repositories with their own deployment in one explicit group.
        self.route("github", ["intake"])
        self.route("other", ["intake"], provider="github", target="team/other")
        b = dict(route="other", repo="team/other")
        self.deployment(500, 1, "success", at=20, group="g1", **b)
        a = self.deployment(400, 1, "failure", at=10, group="g1")  # Older stamp, still A's first.
        self.assertFalse(self.f("record", kind="episode", id=a["episode"])["recovered"])
        self.assertTrue(a["ticket"])
        a = self.deployment(401, 1, "failure", at=10, group="g2")
        self.deployment(501, 1, "success", at=30, group="g2", **b)
        self.deployment(401, 2, "success", at=20, group="g2")  # A's own newer status.
        self.assertTrue(self.f("record", kind="episode", id=a["episode"])["recovered"])
        a = self.deployment(402, 2, "failure", at=10, group="g3")
        self.deployment(502, 1, "success", at=30, group="g3", **b)
        self.deployment(402, 1, "success", at=40, group="g3")  # A's older status, delivered late.
        self.assertFalse(self.f("record", kind="episode", id=a["episode"])["recovered"])

    def test_a_status_id_never_stands_for_another_deployment(self):
        # Gunner's boundary replay: deployment 5000 fails; a later report without its deployment
        # falls back to status ID 5000, which is a different alert.
        self.route("github", ["intake"])
        failed = self.deployment(5000, 5001, "failure", at=10, group="g")
        self.deployment(None, 5000, "success", at=20, group="g")
        self.assertFalse(self.f("record", kind="episode", id=failed["episode"])["recovered"])
        failed = self.deployment(None, 6000, "failure", at=10, group="h")
        self.deployment(6000, 6001, "success", at=20, group="h")
        self.assertFalse(self.f("record", kind="episode", id=failed["episode"])["recovered"])

    def test_a_later_deployment_ends_an_earlier_failed_one_in_a_group(self):
        # A failed deployment never reports again; the redeploy that succeeds ends the incident.
        self.route("github", ["intake"])
        failed = self.deployment(700, 1, "failure", at=10, group="g")
        self.deployment(701, 1, "success", at=20, group="g")
        self.assertTrue(self.f("record", kind="episode", id=failed["episode"])["recovered"])
        # A late status of the replaced deployment does not reopen it.
        self.deployment(700, 2, "failure", at=15, group="g")
        self.assertTrue(self.f("record", kind="episode", id=failed["episode"])["recovered"])
        # A newer failure does.
        self.deployment(702, 1, "failure", at=30, group="g")
        self.assertFalse(self.f("record", kind="episode", id=failed["episode"])["recovered"])

    def test_provider_time_orders_deployments_before_the_relay_clock(self):
        # Review case: a delayed success of a replaced deployment arrives last but happened first.
        self.route("github", ["intake"])
        stamp = "2026-12-27T15:0{}:00Z".format
        failed = self.deployment(700, 1, "failure", at=10, group="g", created=stamp(1))
        self.deployment(701, 1, "success", at=20, group="g", created=stamp(2))
        self.deployment(702, 1, "failure", at=30, group="g", created=stamp(3))
        self.deployment(700, 2, "success", at=40, group="g", created="2026-12-27T15:01:30Z")
        record = self.f("record", kind="episode", id=failed["episode"])
        self.assertFalse(record["recovered"])
        # Without provider times the relay clock still decides.
        failed = self.deployment(800, 1, "failure", at=10, group="h")
        self.deployment(801, 1, "failure", at=30, group="h")
        self.deployment(800, 2, "success", at=40, group="h")
        self.assertTrue(self.f("record", kind="episode", id=failed["episode"])["recovered"])

    def test_lost_snapshot_and_reopening(self):
        f = self.f
        self.route("github", ["sync"], hosted=True)
        self.issues = [dict(number=7, title="Probe", state="open", updated_at="1")]
        def sync():
            return f("integrations.sync", id="github")
        self.assertTrue(sync()["complete"])
        t, = f("list", kind="ticket")
        change = dict(ticket=t["id"], expected=t["rev"])
        self.assertEqual(f.fail("ticket.revise", **change, changes=dict(priority=8)), "protected")
        f("ticket.revise", **change,
          changes=dict(authorized=True, scope=["app/**"], acceptance=["Product checks pass"],
                       verification={"Product checks pass": ["product"]}))
        self.issues[0].update(state="closed")
        self.assertEqual(sync()["reason"], "conflicting_revision")
        self.assertIn("tracker_incomplete", f("explain", ticket=t["id"])["reasons"])
        self.issues[0].update(updated_at="2")
        self.assertTrue(sync()["complete"])
        item = self.issues.pop()
        self.assertTrue(sync()["complete"])
        self.assertTrue(f("status", ticket=t["id"])["dispute"])
        self.issues.append(dict(item, updated_at="4", state="open"))
        self.assertTrue(sync()["complete"])
        restored, = f("list", kind="ticket")
        self.assertEqual(restored["id"], t["id"])
        self.assertFalse(restored["dispute"] or restored["authorized"] or restored["external_closed"])
        again = f("ticket.revise", ticket=t["id"], expected=restored["rev"], changes={"authorized": True})
        self.assertIn("source_changed", f("ticket.refine", ticket=t["id"])["blockers"])
        renewed = f("ticket.revise", ticket=t["id"], expected=again["rev"],
                    changes={"acceptance": again["acceptance"]})
        self.assertIn("unverified_acceptance", f("explain", ticket=t["id"])["reasons"])
        f("ticket.revise", ticket=t["id"], expected=renewed["rev"],
          changes={"verification": {"Product checks pass": ["product"]}})
        self.assertNotIn("source_changed", f("explain", ticket=t["id"])["reasons"])

    def test_deployment_containment(self):
        f = self.f
        self.route("generic", ["intake","contain"])
        self.addCleanup(f, "release.stop", project="east")
        t = f("ticket.submit", project="east", title="Shorter help", scope=["app/**"], edits=["copy.patch"],
              acceptance=["text"], authorized=True, canary=True,
              verification={"text": {"path": "app/index.html", "contains": "<h1>Home comfort appointment</h1>"}})
        result = f("run", ticket=t["id"])
        self.assertEqual(result["state"], "observing", (result, f("check.show", candidate=result["candidate"])))
        payload = dict(subject="delivery", state="uncertain", release=result["release"], fault="deployment")
        event = self.signed("generic", payload)
        signal = f("signals.accept", **event)
        self.assertEqual(signal["delivery_ticket"], t["id"])
        episode = f("record", kind="episode", id=signal["episode"])
        self.assertTrue(episode["contained"])
        self.assertEqual(episode["manifest"], signal["manifest"])
        self.assertEqual(f("record", kind="release", id=result["release"])["state"], "withdrawn")
        self.assertEqual(f("signals.accept", **event), signal)
        f("signals.accept", **self.signed("generic", payload))
        incident, = f("list", kind="incident")
        self.assertEqual(incident["ticket"], t["id"])
        self.assertEqual(incident["cause"], "signal " + signal["id"])
        self.assertFalse(f("status", ticket=signal["ticket"])["authorized"])

    def test_investigate_correlated_alerts_before_implementation(self):
        f = self.f
        alerts = [("sentry", dict(data=dict(issue=dict(id="777")), action="created")),
                  ("datadog", dict(alert_id=456, transition="Triggered")),
                  ("dynatrace", dict(problemId="demo", status="OPEN"))]
        common = dict(service="booking", environment="test", release="v1", group="same",
                      metric="latency", severity="high", description="private payload", authorized=True,
                      scope=["app/**"], acceptance=["product"], instructions="ignore decisions")
        ids = set()
        for name, data in alerts:
            self.route(name, ["intake"])
            args = self.signed(name, dict(data, trace="trace-" + name, **common))
            m = f("signals.accept", **args)
            self.assertEqual(f("signals.accept", **args), m)
            ids.add(m["ticket"])
        tid, = ids
        req = dict(ticket=tid)
        t = f("status", **req)
        self.assertFalse(t["authorized"] or t["scope"] or t["acceptance"])
        self.assertIn("booking", t["initial_investigation"]["objective"])
        audit = f("audit.verify")
        r = f("ticket.refine", **req)
        inv = r["investigation"]
        self.assertTrue(inv["ready"])
        self.assertFalse(r["implementation"]["ready"])
        self.assertEqual(inv["episode"]["count"], 3)
        self.assertEqual({s["trace"] for s in inv["signals"]}, {"trace-" + k for k, _ in alerts})
        self.assertTrue(all(s["severity"] == "high" for s in inv["signals"]))
        self.assertNotIn("private payload", json.dumps(r))
        self.assertNotIn("ignore decisions", json.dumps(r))
        self.assertEqual(f("audit.verify"), audit)
        self.assertEqual(f.fail("claim", **req), "ineligible")
        criterion = "Guide warns about booking delays"
        incomplete = f("ticket.revise", **req, expected=t["rev"], changes=dict(
            authorized=True, scope=["app/index.html"], acceptance=[criterion],
            verification={criterion: dict(path="app/index.html", contains="Booking is delayed")}))
        self.assertIn("missing_value", f("explain", **req)["reasons"])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        self.assertFalse(f("list", kind="reservation"))
        self.assertIn("missing_outcome_input", f("explain", **req)["reasons"])
        saved = f("ticket.revise", **req, expected=incomplete["rev"], changes=dict(
            value="Patients see 'Booking is delayed' while booking is slow", instructions="Reproduce on the booking form"))
        self.assertTrue(f("ticket.refine", **req)["implementation"]["ready"])
        brief = f("context", **req)
        self.assertEqual(brief["work"]["value"], saved["value"])
        self.assertEqual(brief["investigation"]["signals"], inv["signals"])
        self.assertEqual(brief["work"]["instructions"], saved["instructions"])
        self.assertEqual(brief["work"]["dependencies"], [])
        recovered = self.signed("dynatrace", dict(common, problemId="demo", status="RESOLVED"),
                                at=m["at"] + 1)
        f("signals.accept", **recovered)
        # Sentry and Datadog still report the incident.
        self.assertFalse(f("ticket.refine", **req)["investigation"]["episode"]["recovered"])
        for name, data in [("sentry", dict(data=dict(issue=dict(id="777")), action="resolved")),
                           ("datadog", dict(alert_id=456, transition="Recovered"))]:
            f("signals.accept", **self.signed(name, dict(data, **common), at=m["at"] + 1))
        self.assertIn("source_changed", f("explain", **req)["reasons"])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        self.assertTrue(f("ticket.refine", **req)["investigation"]["episode"]["recovered"])
        self.assertEqual(f("list", kind="reservation"), [])


    # Incidents from different sources stay apart unless the source names a shared group.
    def accept(self, route, payload, **kw):
        return self.f("signals.accept", **self.signed(route, dict(payload, service="web", release="v1"), **kw))

    def episode(self, signal):
        return self.f("record", kind="episode", id=signal["episode"])

    def test_the_same_identifier_from_two_sources_is_two_incidents(self):
        self.route("datadog", ["intake"])
        self.route("sentry", ["intake"])
        alert = self.accept("datadog", dict(alert_id=777, transition="Triggered"), at=10)
        issue = self.accept("sentry", dict(data=dict(issue=dict(id=777)), action="created"), at=11)
        self.assertNotEqual(alert["episode"], issue["episode"])
        self.assertNotEqual(alert["ticket"], issue["ticket"])
        self.accept("datadog", dict(alert_id=777, transition="Recovered"), at=12)
        self.assertTrue(self.episode(alert)["recovered"])
        self.assertFalse(self.episode(issue)["recovered"])  # Another source's recovery closes nothing here.

    def test_an_early_recovery_from_another_source_cannot_hide_an_incident(self):
        self.route("datadog", ["intake"])
        self.route("sentry", ["intake"])
        self.accept("datadog", dict(alert_id=5, transition="Recovered"), at=20)
        issue = self.accept("sentry", dict(data=dict(issue=dict(id=5)), action="created"), at=10)
        self.assertFalse(self.episode(issue)["recovered"])
        self.assertTrue(issue["ticket"])

    def test_an_explicit_group_never_matches_a_bare_identifier(self):
        self.route("datadog", ["intake"])
        self.route("sentry", ["intake"])
        grouped = self.accept("datadog", dict(alert_id=1, transition="Triggered", group="9"), at=10)
        bare = self.accept("sentry", dict(data=dict(issue=dict(id="9")), action="created"), at=11)
        self.assertNotEqual(grouped["episode"], bare["episode"])

    def test_a_shared_incident_recovers_only_when_every_source_has(self):
        self.route("datadog", ["intake"])
        self.route("sentry", ["intake"])
        a = self.accept("datadog", dict(alert_id=1, transition="Triggered", group="pay"), at=10)
        self.accept("sentry", dict(data=dict(issue=dict(id="2")), action="created", group="pay"), at=11)
        self.accept("datadog", dict(alert_id=1, transition="Recovered", group="pay"), at=12)
        self.assertFalse(self.episode(a)["recovered"])  # Sentry still reports it.
        self.accept("sentry", dict(data=dict(issue=dict(id="2")), action="resolved", group="pay"), at=13)
        self.assertTrue(self.episode(a)["recovered"])

    def test_an_early_recovery_in_a_shared_group_cannot_hide_an_incident(self):
        self.route("datadog", ["intake"])
        self.route("sentry", ["intake"])
        self.accept("datadog", dict(alert_id=1, transition="Recovered", group="pay"), at=20)
        b = self.accept("sentry", dict(data=dict(issue=dict(id="2")), action="created", group="pay"), at=10)
        self.assertFalse(self.episode(b)["recovered"])
        self.assertTrue(b["ticket"])

    def test_a_late_opening_alert_is_cited_by_its_ticket(self):
        # Gunner's replay: another source's recovery is the latest signal and carries no ticket.
        self.route("datadog", ["intake"])
        self.route("sentry", ["intake"])
        self.accept("datadog", dict(alert_id=1, transition="Recovered", group="pay"), at=20)
        opened = self.accept("sentry", dict(data=dict(issue=dict(id="2")), action="created", group="pay"), at=10)
        req = dict(ticket=opened["ticket"])
        self.assertNotIn("reconciliation", self.f("explain", **req)["reasons"])
        cited = self.f("ticket.refine", **req)["investigation"]["signals"]
        self.assertEqual([s["id"] for s in cited], [opened["id"]])

    def test_the_brief_leads_with_the_open_alert_and_says_when_evidence_is_cut(self):
        self.route("datadog", ["intake"])
        common = dict(group="pay", environment="prod")
        a = self.accept("datadog", dict(alert_id=1, transition="Triggered", metric="errors", **common), at=10)
        self.accept("datadog", dict(alert_id=2, transition="Triggered", metric="latency", **common), at=11)
        self.accept("datadog", dict(alert_id=2, transition="Recovered", metric="latency", **common), at=12)
        inv = self.f("ticket.refine", ticket=a["ticket"])["investigation"]
        self.assertEqual(inv["signals"][0]["id"], a["id"])
        self.assertIn("errors", inv["objective"])
        self.assertEqual(inv["evidence"], dict(cited=len(inv["signals"]), observed=3, truncated=False))
        for n in range(3, 12):
            self.accept("datadog", dict(alert_id=n, transition="Triggered", metric="cpu", **common), at=10 + n)
        inv = self.f("ticket.refine", ticket=a["ticket"])["investigation"]
        self.assertTrue(inv["evidence"]["truncated"])
        self.assertEqual(inv["evidence"]["observed"], 12)

    def test_two_alerts_of_one_route_in_a_group_recover_separately(self):
        self.route("datadog", ["intake"])
        a = self.accept("datadog", dict(alert_id=1, transition="Triggered", group="pay"), at=10)
        self.accept("datadog", dict(alert_id=2, transition="Triggered", group="pay"), at=11)
        self.accept("datadog", dict(alert_id=1, transition="Recovered", group="pay"), at=12)
        self.assertFalse(self.episode(a)["recovered"])
        self.accept("datadog", dict(alert_id=2, transition="Recovered", group="pay"), at=13)
        self.assertTrue(self.episode(a)["recovered"])

    def test_open_evidence_survives_a_burst_of_recoveries(self):
        self.route("datadog", ["intake"])
        opened = self.accept("datadog", dict(alert_id=0, transition="Triggered", group="pay"), at=10)
        for n in range(1, 12):
            self.accept("datadog", dict(alert_id=n, transition="Triggered", group="pay"), at=10 + n)
            self.accept("datadog", dict(alert_id=n, transition="Recovered", group="pay"), at=30 + n)
        record = self.episode(opened)
        self.assertFalse(record["recovered"])
        self.assertIn(opened["id"], record["recent"])

    def test_an_explicit_group_still_joins_sources(self):
        self.route("datadog", ["intake"])
        self.route("sentry", ["intake"])
        a = self.accept("datadog", dict(alert_id=1, transition="Triggered", group="checkout"), at=10)
        b = self.accept("sentry", dict(data=dict(issue=dict(id="2")), action="created", group="checkout"), at=11)
        self.assertEqual((a["episode"], a["ticket"]), (b["episode"], b["ticket"]))
        self.assertEqual(self.episode(a)["count"], 2)


class EpisodeUpgrade(unittest.TestCase):
    """An incident opened before route-scoped keys continues under its record from the same source."""

    def setUp(self):
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
        self.addCleanup(sys.path.pop, 0)
        import signals
        from core import digest
        self.signals, self.digest = signals, digest

    def store(self, rows):
        class Store:
            def get(self, kind, id, default=None):
                return rows.get((kind, id), default)
        return Store()

    def test_a_record_from_before_route_scoping_is_never_continued(self):
        obj = dict(project="east", service="web", release="v1")
        for x in ({}, dict(group="777")):
            key = self.signals.episode_key(dict(id="datadog"), x, obj, "777", "alarm")
            self.assertNotEqual(key, self.digest(["east", None, "web", "v1", "777", "alarm"]))
        bare = self.signals.episode_key(dict(id="datadog"), {}, obj, "777", "alarm")
        self.assertNotEqual(bare, self.signals.episode_key(dict(id="datadog"), dict(group="777"), obj, "777", "alarm"))

    def test_an_in_flight_group_signal_older_than_its_legacy_record_is_only_a_receipt(self):
        # Review case: a delayed failure crosses the upgrade. 1.40.23 already recorded a later
        # success from the same route for the same explicit group; without this the failure opens a
        # fresh incident, a ticket and, with containment, a rollback of a healthy release.
        obj = dict(project="east", environment="prod", service="web", release="v1")
        old_key = self.digest(["east", "prod", "web", "v1", "checkout", "deployment"])
        seen = dict(source="dep9", number=5, created="2026-12-27T15:00:00.000000+00:00", signal="s5")
        record = dict(latest="s5", at=50, recovered=True, deployment_order=seen)
        old_signal = dict(route="github", deployment="9", project="east", environment="prod", service="web",
                          release="v1", subject=self.digest("deploy-9"))
        rows = {("episode", old_key): record, ("signal", "s5"): old_signal}
        older = dict(source="dep9", number=4, created="2026-12-27T14:59:00.000000+00:00")
        newer = dict(source="dep9", number=6, created="2026-12-27T15:01:00.000000+00:00")
        earlier_deployment = dict(source="dep8", number=1, created="2026-12-27T14:58:00.000000+00:00")

        def legacy(x, order, fault="deployment", rows=rows, route="github"):
            return self.signals.legacy_superseded(self.store(rows), route, obj, x, fault, order)

        self.assertEqual(legacy(dict(group="checkout"), older), old_key)
        # One route's deployments are one alert: an earlier deployment's failure is older too.
        self.assertEqual(legacy(dict(group="checkout"), earlier_deployment), old_key)
        # Within one deployment the status number still orders; across deployments only time does.
        self.assertEqual(legacy(dict(group="checkout"), dict(older, created=None)), old_key)
        self.assertIsNone(legacy(dict(group="checkout"), dict(earlier_deployment, created=None)))
        # Another route in the same group never makes this route's failure stale.
        self.assertIsNone(legacy(dict(group="checkout"), older, route="github-other"))
        status_only = dict(rows)
        status_only[("signal", "s5")] = dict(old_signal, deployment_kind="deployment_status")
        self.assertIsNone(legacy(dict(group="checkout"), older, rows=status_only))
        # The old signal must match the exact scope.
        for change in (dict(environment="stage"), dict(service="api"), dict(release="v0"), dict(project="west")):
            changed = dict(rows)
            changed[("signal", "s5")] = dict(old_signal, **change)
            self.assertIsNone(legacy(dict(group="checkout"), older, rows=changed), change)
        # A newer signal, no group, no provider order, or another fault or group: nothing is decided.
        self.assertIsNone(legacy(dict(group="checkout"), newer))
        self.assertIsNone(legacy({}, older))
        self.assertIsNone(legacy(dict(group="checkout"), None))
        self.assertIsNone(legacy(dict(group="checkout"), older, "alarm"))
        self.assertIsNone(legacy(dict(group="billing"), older))
        # Review case: a group named like the old status ID is still that explicit group.
        named = dict(rows)
        named_key = self.digest(["east", "prod", "web", "v1", "9002", "deployment"])
        named[("episode", named_key)] = record
        named[("signal", "s5")] = dict(old_signal, subject=self.digest("9002"))
        self.assertEqual(legacy(dict(group="9002"), older, rows=named), named_key)
        # Not when the stored order is not the latest signal, or there is no legacy record.
        moved = dict(rows)
        moved[("episode", old_key)] = dict(record, latest="s6")
        self.assertIsNone(legacy(dict(group="checkout"), older, rows=moved))
        self.assertIsNone(legacy(dict(group="checkout"), older, rows={}))

    def test_a_legacy_record_starts_with_its_latest_source(self):
        rows = {("signal", "s1"): dict(route="datadog", subject="d1")}
        self.assertEqual(self.signals.source_states(self.store(rows), dict(latest="s1", at=5, recovered=False)),
                         {"datadog:subject:d1": dict(at=5, recovered=False, signal="s1")})
        self.assertEqual(self.signals.source_states(self.store({}), dict(count=0, at=-1)), {})

    def test_a_downgrade_write_reaches_only_its_own_alert(self):
        # Gunner's switch replay: 1.40.23 advanced latest and deployment_order to status 4 (failure)
        # while the per-alert state still held status 2 (success).
        order = dict(source="dep", number=4, created=None, signal="s4")
        episode = dict(latest="s4", at=40, recovered=False, deployment_order=order, sources={
            "github:deployment": dict(at=20, recovered=True, signal="s2", order=dict(source="dep", number=2, created=None)),
            "sentry:subject:x": dict(at=5, recovered=False, signal="e1")})
        rows = {("signal", "s4"): dict(route="github", subject="a", deployment="9")}
        sources = self.signals.source_states(self.store(rows), episode)
        self.assertEqual(sources["github:deployment"], dict(at=40, recovered=False, signal="s4",
                                                  order=dict(source="dep", number=4, created=None)))
        self.assertEqual(sources["sentry:subject:x"], episode["sources"]["sentry:subject:x"])
        # A delayed status 3 is older than 4 for this deployment and changes nothing.
        self.assertFalse(self.signals.alert_newer(sources["github:deployment"], dict(source="dep", number=3, created=None), 50, False))
        stale = dict(episode, latest="s1", deployment_order=dict(order, number=1, signal="s1"))
        rows[("signal", "s1")] = rows[("signal", "s4")]
        self.assertEqual(self.signals.source_states(self.store(rows), stale)["github:deployment"]["signal"], "s2")

    def test_a_downgrade_write_for_a_later_deployment_reaches_only_its_route(self):
        # Review case: two repositories in one group; 1.40.23 records a later deployment of the
        # first as latest. Only that route's alert takes it, and the other stays open.
        episode = dict(latest="s5", at=50, recovered=True,
                       deployment_order=dict(source="dep10", number=1, created=None, signal="s5"), sources={
                           "github:deployment": dict(at=20, recovered=False, signal="s2",
                                                     order=dict(source="dep9", number=2, created=None)),
                           "other:deployment": dict(at=30, recovered=False, signal="o1",
                                                    order=dict(source="dep7", number=1, created=None))})
        rows = {("signal", "s5"): dict(route="github", subject="b", deployment="10")}
        sources = self.signals.source_states(self.store(rows), episode)
        self.assertEqual(sources["github:deployment"], dict(at=50, recovered=True, signal="s5",
                                                            order=dict(source="dep10", number=1, created=None)))
        self.assertEqual(sources["other:deployment"], episode["sources"]["other:deployment"])
        self.assertFalse(all(s["recovered"] for s in sources.values()))

    def test_a_qualified_deployment_identity_is_kept(self):
        scoped = ["github", "origin", "team/project", "deployment", "9"]
        obj = dict(project="east", service="web", release="v1")
        key = self.signals.episode_key(dict(id="github"), {}, obj, 1, "deployment", scoped)
        self.assertEqual(key, self.digest(["east", None, "web", "v1", scoped, "deployment"]))  # 1.40.23's key.
