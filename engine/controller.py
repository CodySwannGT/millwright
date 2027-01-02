import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import json

from core import Context, Error, canonical, catalog, digest, require, safe, uid


def invoke(q, *, timer=False):
    op = q["op"]
    a = q.get("args", {})
    require(isinstance(a, dict) and q.get("schema") == 1, "schema")
    req = safe(q.get("request") or uid())
    r = dict(
        schema=1,
        request=req,
        target=op,
        ok=True,
        reason="ok",
        next=None,
        evidence=[],
        revision=0,
        instance=None,
    )
    if op == "help":
        return dict(
            r,
            result=dict(
                usage="millwright [--host SSH_ALIAS] <operation> [JSON object or - for stdin] [--request ID] [--pretty]",
                issue_ownership=dict(default="factory", factory="All GitHub issues", shared="Only labeled issues"),
                # What a client can rely on, typed, rather than read from the descriptions below. An edit of
                # ticket.submit and ticket.revise may name a file of at most max_bytes (agents.EDIT_FILE).
                features=dict(edit_file=dict(max_bytes=128 << 20)),
                operations={
                    "setup": "Initialize private MW_HOME [--guided | --config FILE]",
                    "embed plan": "Preview native checkout guidance locally {root?,remove?}",
                    "embed apply": "Reconcile reviewed checkout changes locally {root?,expected,remove?}",
                    "embed status": "Inspect native checkout guidance locally {root?}",
                    "embed context": "Find committed project knowledge locally {root?,query}",
                    "platform.notes": "View installed release history",
                    "project migrate --from lisa": "Plan a Lisa transfer for explicit root paths",
                    "gateway --help": "Separate credential gateway, local client and MCP tools",
                    "ci collect --help": "Collect scoped CI timing evidence without starting a workflow",
                    "ci history --help": "Summarize how a project's own checks really ran, for its readiness report",
                    "ci observe --help": "Inspect GitHub Actions timing or append a bounded observation",
                    "enroll --help": "Preview, enroll or verify a project from GitHub or local Git sources",
                    "login --help": "Sign in to OpenAI or Anthropic on a factory or check both logins",
                    "session --help": "Measure one selected local session on an existing ticket",
                    "door --help": "Let agents outside the factory ask and open tickets, each place with its own key",
                    "factory --help": "Local operator commands for AWS and SSH, agent skills and MCP",
                    "serve": "Run local controller until stopped",
                    "rpc": "JSON request on stdin",
                    "audit.verify": "Verify event chain",
                    "record": "Read {kind,id}",
                    "list": "List {kind,workloads?}. For projects, workloads=true excludes worker qualification runs",
                    "evidence": "Read verified text by hash",
                    **{k: v[1] for k, v in sorted(catalog().items())},
                },
            ),
        )
    restricted = q.get("restricted") or q.get("token") is not None
    require(not restricted or op != "setup", "denied")
    home = Path(os.environ["MW_HOME"]).resolve()
    # An exhausted volume can prevent even the first SQLite WAL read.
    # Report only local disk state, never ledger or authorization data.
    if not restricted and "target" not in q and "request" not in q and op in ("health", "tick"):
        from ops_health import emergency

        pressure = emergency(home, op)
        if pressure:
            return dict(r, result=pressure, next="Free unprotected storage and run health again.")
    storage_preview = op == "workspace.storage" and "approve" not in a
    snapshot = not restricted and "request" not in q and (op in ("record", "list", "backup.receipt") or storage_preview)
    # Somebody outside may ask long questions. They read beside the factory's work and never hold it up.
    outsider = restricted and str(q.get("token", "")).startswith("outside:")
    snapshot = snapshot or outsider and "request" not in q and op in ("outside.ask", "outside.projects", "outside.tickets")
    c = Context(home, req, op == "setup", snapshot=snapshot)
    r.update(instance=c.instance)
    try:
        require(q.get("target", c.instance) == c.instance, "wrong_instance")
        if restricted and str(q.get("token", "")).startswith("inspect:"):
            import access

            access.authorize(c, q["token"], op, a)
        elif outsider:
            import outside

            outside.authorize(c, q["token"], op)
        elif restricted:
            import ops

            c.actor, c.role = ops.authenticate(c, q.get("token", ""))
            allowed = {"worker": {"worker.pull", "worker.return", "worker.heartbeat",
                                  "worker.checkout", "worker.chunk"}, "enroll": {"join"}}
            require(op in allowed.get(c.role, set()), "denied")
        if op == "worker.capacity":
            # Advisory observations must be fresh even with an explicit request ID.
            # Close the transaction without persisting a request or reservation.
            require(c.role == "owner", "denied")
            return dict(r, result=c.call(op, a))
        if op == "worker.chunk":
            # A range read is repeatable only while the lease is current. Never put
            # source bytes in requests, even temporarily, or serve a cached range.
            require(c.role == "worker", "worker_token_required")
            part = c.call(op, a)
            require(ops.authenticate(c, q["token"]) == (c.actor, c.role), "WORKER_REVOKED")
            return dict(r, result=part)
        key = c.role + "/" + c.actor + "/" + (digest(q["token"]) + "/" if restricted else "") + req
        fp = digest([op, a, c.instance, c.role])
        prev = c.db.execute("select * from requests where id=?", (key,)).fetchone()
        if prev:
            require(fp == prev["fingerprint"], "request_conflict")
            require(
                prev["response"],
                "reconcile",
                "Operation crossed a durable boundary. Inspect history before retrying.",
            )
            receipt = json.loads(prev["response"])
            if op in ("restore", "restore.checked"):
                import ops

                receipt = ops.readback(c, receipt)
            if op == "worker.checkout":
                import worker_chunks

                worker_chunks.current(c, receipt["result"])
            return receipt
        if op == "health" and "request" not in q and not a.get("heartbeat"):
            c.observe_storage = not restricted and not a.get("deep") and "max_bytes" not in a and c.db.total_changes == 0
            return dict(r, result=c.call(op, a))
        if not c.snapshot:
            c.db.execute("insert into requests values(?,?,NULL)", (key, fp))
        if timer and op == "tick" and not restricted and "request" not in q and "target" not in q and not a:
            c.poll = q["poll"] if isinstance(q.get("poll"), dict) else {}
        result = c.call(op, a)
        if c.role == "inspector":
            result = access.filter_result(c, op, result)
        r.update(
            instance=c.instance,
            result=result,
            revision=result.get("rev", 0) if isinstance(result, dict) else 0,
        )
        if isinstance(result, dict):
            r["evidence"] = result.get("evidence", [])
        if outsider:
            outside.used(c)
        if c.db.in_transaction and not c.snapshot:
            if (
                op
                in (
                    "status",
                    "metrics.catalog",
                    "metrics.query",
                    "metrics.otlp",
                    "metrics.compare",
                    "metrics.explain",
                    "metrics.status",
                    "metrics.stops",
                    "metrics.timeline",
                    "metrics.score",
                    "metrics.history",
                    "metrics.reconcile",
                    "improvement.next",
                    "ticket.refine",
                    "mission.status",
                    "lanes.assess",
                    "lanes.status",
                    "lanes.readiness",
                    "quality.guardrails",
                    "ontology.ask",
                    "outside.ask",
                    "outside.projects",
                    "outside.tickets",
                    "outside.list",
                    "intake.status",
                    "intake.past",
                    "objective.result",
                    "capability.inventory",
                    "github.inventory",
                    "mission.portfolio",
                    "list",
                    "record",
                    "explain",
                    "history",
                    "backup.receipt",
                    "evidence",
                    "audit.verify",
                    "tick",
                    "dispatch",
                    "logs",
                    "workspace.list",
                )
                and "request" not in q
            ):
                c.db.execute("delete from requests where id=?", (key,))
            else:
                c.db.execute("update requests set response=? where id=?", (canonical(r), key))
            c.unlock()
        return r
    except Error as e:
        c.db.rollback()
        return dict(
            r, ok=False, reason=e.code, message=str(e), next=e.next or "Review status, inputs and governing revisions."
        )
    finally:
        c.close()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        q = json.load(sys.stdin)
        print(canonical(invoke(q, timer=sys.argv[1:] == ["--service-poll"])))
    except Exception as e:
        if os.environ.get("MW_DEBUG"):
            import traceback

            traceback.print_exc()
        q = locals().get("q", {})
        print(
            canonical(
                dict(
                    schema=1,
                    ok=False,
                    request=q.get("request") or uid(),
                    target=q.get("op"),
                    evidence=[],
                    revision=None,
                    instance=None,
                    reason=getattr(
                        e,
                        "code",
                        "invalid_input"
                        if isinstance(e, (ValueError, KeyError, TypeError))
                        else "operation_failed",
                    ),
                    message=str(e) if isinstance(e, Error) else type(e).__name__,
                    next="Check arguments and doctor.",
                )
            )
        )
