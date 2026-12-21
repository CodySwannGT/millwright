"""Explicit, project-bound observation sharing. Transport carries no execution authority."""

import base64
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from core import canonical, digest, now, require, safe
import metric_store as store
import metrics
import outcome_evidence


def identity(c):
    key = c.home / "keys" / "observations.pem"
    pin = c.get("metric_key", c.instance)
    require(key.resolve() == key, "unsafe_observation_key")
    if not key.exists():
        require(not pin, "restore_observation_key")
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", key], check=True, timeout=5)
        key.chmod(0o600)
    stat = key.stat()
    require(
        key.is_file() and stat.st_uid == os.getuid() and stat.st_nlink == 1 and not stat.st_mode & 0o077,
        "unsafe_observation_key",
    )
    public = subprocess.check_output(["openssl", "pkey", "-in", key, "-pubout"], text=True, timeout=5)
    if pin:
        require(pin["fingerprint"] == digest(public), "restore_observation_key")
    else:
        c.put("metric_key", c.instance, dict(fingerprint=digest(public)), 0)
    return dict(producer=c.instance, public=public)


def sign_key(path, body):
    with tempfile.NamedTemporaryFile() as msg:
        msg.write(canonical(body).encode())
        msg.flush()
        signature = subprocess.check_output(
            ["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", path, "-in", msg.name], timeout=5
        )
        return dict(payload=body, signature=base64.b64encode(signature).decode())


def verify(public, envelope):
    with tempfile.TemporaryDirectory() as tmp:
        pub, msg, sig = (Path(tmp) / n for n in ("pub", "msg", "sig"))
        pub.write_text(public)
        msg.write_text(canonical(envelope["payload"]))
        signature = envelope["signature"]
        require(
            isinstance(signature, str) and re.fullmatch(r"[A-Za-z0-9+/]{86}==", signature),
            "invalid_signature",
        )
        sig.write_bytes(base64.b64decode(signature, validate=True))
        check = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", pub, "-in", msg, "-sigfile", sig],
            capture_output=True,
            timeout=5,
        )
        require(check.returncode == 0, "invalid_signature")


def grant(c, op, project, a):
    import metric_events

    sending = op == "metrics.share"
    side = "recipient" if sending else "producer"
    peer = safe(a.get(side))
    expected = a.get("expected")
    enabled = a.get("enabled", True)
    require(type(expected) is int and type(enabled) is bool and peer != c.instance, "invalid_metric_grant")
    kind = "metric_share" if sending else "metric_peer"
    key = digest([project, peer])
    old = c.get(kind, key, {})
    if not enabled:
        require(old and set(a) == {"project", side, "expected", "enabled"}, "invalid_metric_grant")
        return c.put(kind, key, dict(old, enabled=False), expected)
    source = a.get("source", "factory")
    fields = {"project", side, "expected", "enabled"}
    data = dict(project=project, peer=peer, enabled=True, source=source)
    if not sending:
        fields |= {"public", "source", "freshness"}
        public = a.get("public")
        freshness = a.get("freshness", 86400)
        require(
            source in ("github-actions", "factory", "evidence")
            and isinstance(public, str)
            and re.fullmatch(
                r"-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=\n-----END PUBLIC KEY-----\n?",
                public,
            )
            and type(freshness) is int
            and 60 <= freshness <= 2592000,
            "invalid_metric_producer",
        )
        data.update(public=public, freshness=freshness)
    if source == "factory":
        fields.add("metrics")
        names = a.get("metrics")
        require(
            isinstance(names, list)
            and 0 < len(names) <= 128
            and all(
                isinstance(n, str) and n in metrics.catalog() and n not in metric_events.INSTALLATION
                for n in names
            ),
            "invalid_measure",
        )
        data["metrics"] = sorted(set(names))
    elif source == "github-actions":
        fields.add("repository_id")
        rid = a.get("repository_id")
        require(type(rid) == int and rid > 0, "metric_repository")
        data["repository_id"] = rid
    require(set(a) <= fields, "invalid_metric_grant")
    # A producer identifier never changes its key or granted measures in place.
    require(
        not old or all(old.get(k) == v for k, v in data.items() if k not in ("enabled", "freshness")),
        "new_metric_identity_required",
    )
    if not sending and old and not old["enabled"]:
        data["complete"] = False
    return c.put(kind, key, {**old, **data}, expected)


def outgoing(c, project, a):
    dest = safe(a.get("recipient"))
    require(set(a) <= {"project", "recipient", "ack"}, "metric_scope")
    policy = c.need("metric_share", digest([project, dest]))
    require(policy["enabled"], "metric_disabled")
    key = policy["id"]
    prev = c.get("metric_out", key, {})
    ack = a.get("ack")
    if prev and not ack:
        return json.loads(c.read(prev["blob"]))
    require(ack == prev.get("receipt"), "invalid_metric_ack")
    names = policy["metrics"]
    after, ref = prev.get("after", [0, ""])
    with store.opened(c, metrics.definition()) as (db, state):
        require(state["complete"], "metrics_catching_up")
        rows = db.execute(
            """SELECT * FROM facts WHERE project=? AND origin='' AND
                (seq,ref)>(?,?) AND metric IN (SELECT value FROM json_each(?)) ORDER BY seq,ref LIMIT ?""",
            (project, after, ref, canonical(names), store.PAGE + 1),
        ).fetchall()
    events = []
    for r in rows[: store.PAGE]:
        f = store.decode(r)
        # No free-form labels or cross-project identifiers leave this controller.
        tags = metrics.shared_tags(project, c.instance, f["source"], f["tags"], f["metric"])
        stable = f["source"] in metrics.PROVIDER or f["metric"] in outcome_evidence.METRICS
        events.append(
            dict(
                project=project,
                source=f["source"],
                metric=f["metric"],
                id=store.provider_id(f["id"]) if stable else digest(f["id"]),
                revision=f["revision"],
                at=f["at"],
                amount=f["amount"],
                tags=tags,
            )
        )
        after, ref = f["seq"], f["ref"]
    # A full page says nothing about the upstream observer's coverage.
    coverage = not state["truncated"] and not any(metrics.feed_gaps(c, project, n) for n in names)
    body = dict(
        schema=1,
        source="factory",
        definition=metrics.definition(),
        project=project,
        producer=identity(c)["producer"],
        recipient=dest,
        sequence=prev.get("sequence", 0) + 1,
        at=now(),
        events=events,
        complete=coverage and len(rows) <= store.PAGE,
        prior=ack,
        metrics=names,
    )
    env = sign_key(c.home / "keys" / "observations.pem", body)
    c.put(
        "metric_out",
        key,
        dict(
            sequence=body["sequence"],
            receipt=digest(env),
            after=[after, ref],
            blob=c.blob(canonical(env).encode()),
        ),
    )
    return env


def incoming(c, project, a):
    env = a.get("envelope")
    require(
        set(a) == {"project", "envelope"}
        and isinstance(env, dict)
        and set(env) == {"payload", "signature"}
        and isinstance(env["payload"], dict),
        "invalid_metric_page",
    )
    b = env["payload"]
    peer = safe(b.get("producer"))
    pin = c.need("metric_peer", digest([project, peer]))
    require(
        pin["enabled"] and b.get("project") == project and b.get("source") == pin["source"], "metric_scope"
    )
    verify(pin["public"], env)
    fields = {"schema", "source", "project", "at", "events", "sequence", "producer", "complete"}
    actions = pin["source"] == "github-actions"
    evidence = pin["source"] == "evidence"
    fields |= {"repository_id"} if actions else {"recipient", "prior"}
    if not actions and not evidence:
        fields |= {"definition", "metrics"}
    require(
        set(b) == fields
        and type(b["at"]) is int
        and 0 < b["at"] <= now() + 30
        and type(b["schema"]) is int and b["schema"] == 1
        and type(b["sequence"]) is int
        and isinstance(b["events"], list)
        and type(b["complete"]) is bool,
        "invalid_metric_page",
    )
    receipt = digest(env)
    if pin.get("receipt") == receipt:
        return dict(accepted=0, duplicates=len(b["events"]), sequence=b["sequence"], ack=receipt)
    require(
        b["sequence"] == pin.get("sequence", 0) + 1 and b["at"] >= pin.get("observed", 0), "metric_sequence"
    )
    if evidence:
        require(b["recipient"] == c.instance and b["prior"] == pin.get("receipt"), "metric_scope")
        result = outcome_evidence.ingest(c, b, receipt)
        c.blob(canonical(env).encode())
    elif actions:
        require(
            b["repository_id"] == pin["repository_id"]
            and all(
                isinstance(f, dict)
                and isinstance(f.get("tags"), dict)
                and f["tags"].get("repository") == str(pin["repository_id"])
                for f in b["events"]
            ),
            "metric_repository",
        )
    else:
        require(
            b["definition"] == metrics.definition()
            and b["recipient"] == c.instance
            and b["prior"] == pin.get("receipt")
            and b["metrics"] == pin["metrics"]
            and all(isinstance(f, dict) and f.get("metric") in pin["metrics"] for f in b["events"]),
            "metric_scope",
        )
    if not evidence:
        result = metrics.record(
            c,
            dict(
                project=project,
                source=b["source"],
                events=b["events"],
                complete=b["complete"],
                feed=("ci-" + digest(peer)) if actions else peer,
            ),
            origin="" if actions else peer,
            stamp=b["at"],
        )
    c.put(
        "metric_peer",
        pin["id"],
        dict(
            pin,
            sequence=b["sequence"],
            observed=b["at"],
            receipt=receipt,
            complete=result["complete"],
            expired=result["expired"],
        ),
        pin["rev"],
    )
    return dict(result, sequence=b["sequence"], ack=receipt)


def handle(c, op, a):
    if op == "metrics.identity":
        return identity(c)
    p = metrics.project_scope(c, a)
    require(p, "metric_scope")
    if op in ("metrics.trust", "metrics.share"):
        return grant(c, op, p, a)
    if op == "metrics.export":
        return outgoing(c, p, a)
    return incoming(c, p, a)
