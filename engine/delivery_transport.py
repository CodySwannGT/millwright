"""Narrow attested service boundary shared by self-hosted CI and distribution.

The receiver is independently provisioned. It must verify signed requests,
deduplicate IDs and expose the resulting state through signed GET readback.
"""

import hashlib
import hmac
import re
import json
import urllib.error
import urllib.request

from core import Error, canonical, digest, now, require, safe
from ops import NoRedirect, secret


OUTAGE_HOLD = 60


def destination_name(name):
    """Never substitute a grant reference or address for a missing destination alias."""
    try:
        return safe(name)
    except Error:
        return None


def announcement_readbacks(c, project):
    """Only local facts about unresolved writes. A missing receipt never authorizes a repeat send."""
    rows = c.db.execute(
        """SELECT id, json_extract(data, '$.destination'), json_extract(data, '$.started') AS started,
                  json_extract(data, '$.last_readback')
           FROM records WHERE kind='delivery_effect' AND json_extract(data, '$.project')=?
             AND json_extract(data, '$.action')='announce' AND json_extract(data, '$.state') IN ('pending','waiting')
             AND json_extract(data, '$.started')<=? ORDER BY started, id""",
        (project, now() - OUTAGE_HOLD),
    )
    guidance = ("Check the original ID with the receiver before taking action. "
                "Review any correction separately. Use notes.compensate only for a confirmed announcement "
                "on a withdrawn release.")
    pending = []
    for key, name, started, result in rows:
        name = destination_name(name)
        if result not in ("not_observed", "absent", "waiting", "invalid_receipt", "unavailable"):
            result = "unknown"
        pending.append(dict(effect=key, destination=name, started=started, last_readback=result, next=guidance))
    return pending


def deliver(c, project, target, action, body, *, readback=False, destination=None):
    origin = target["origin"].rstrip("/")
    ref = target["credential"]
    grant = c.need("grant", ref)
    require(origin == grant.get("url"), "unapproved_target")
    token = secret(c, ref, action, project).encode()
    payload = canonical(body).encode()
    effect = digest([c.instance, project, action, origin, ref, digest(payload)])
    previous = c.get("delivery_effect", effect)
    if previous and previous["state"] == "confirmed" and not readback:
        return previous["receipt"]
    block = c.get("delivery_outage", ref, {})
    require(block.get("retry", 0) <= now(), "service_unavailable")
    name = "checks" if action == "ci" else "announcements"
    path = "/" + name + "/" + effect
    if readback:
        require(previous is not None, "missing_receipt")

    def mac(message):
        return hmac.new(token, message.encode(), hashlib.sha256).hexdigest()

    def request(method, data=b""):
        req = urllib.request.Request(
            origin + path,
            data=data or None,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": effect,
                "X-Signature": mac(method + "\n" + path + "\n" + digest(data)),
            },
        )
        try:
            with urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({})).open(
                req, timeout=5
            ) as response:
                reply = response.read(65536)
                signature = mac("RECEIPT\n" + path + "\n" + digest(reply))
                require(
                    hmac.compare_digest(response.headers.get("X-Signature", ""), signature), "bad_receipt"
                )
                observed = json.loads(reply)
                require(observed["input"] == digest(payload) and observed["id"] == effect, "stale_receipt")
                return observed
        except urllib.error.HTTPError as e:
            e.close()
            if method == "GET" and e.code == 404:
                return None
            raise

    record = dict(
        state="pending",
        project=project,
        action=action,
        body_hash=digest(payload),
        ref=ref,
        started=now(),
        attempt=(previous or {}).get("attempt", 0) + 1,
    )

    if action == "announce" and previous:
        # A retry must not reset the clock or assign today's policy name to an older intent.
        record.update(started=previous["started"], destination=previous.get("destination"))

    def exchange(method, data=b"", *, allow_missing=False):
        try:
            observed = request(method, data)
            require(observed or allow_missing, "unconfirmed")
            if action == "announce" and observed is not None:
                require(isinstance(observed.get("state"), str), "bad_receipt")
            return observed
        except (OSError, ValueError, TypeError, KeyError, Error) as e:
            if action == "announce" and method == "GET" and not allow_missing:
                result = "unavailable" if isinstance(e, OSError) else "invalid_receipt"
                if isinstance(e, Error) and e.code == "unconfirmed":
                    result = "absent"
                c.put("delivery_effect", effect, dict(previous or record, last_readback=result))
            c.put("delivery_outage", ref, dict(retry=now() + OUTAGE_HOLD, reason=type(e).__name__))
            c.commit()
            raise Error("service_unavailable", ref) from e

    if action == "ci" and not readback:
        c.put("delivery_effect", effect, record)
        c.commit()
    # An announcement receipt can lag the write. Once an intent exists,
    # even a 404 must lead to readback only. No-charge CI keeps its retries.
    can_start = not readback and (action == "ci" or previous is None)
    receipt = exchange("GET", allow_missing=can_start)
    if receipt is None:
        if action == "announce":
            # A failed initial GET leaves no intent. Commit before the PUT
            # so a restart can reconcile, but never submit the same note again.
            record.update(started=now(), destination=destination_name(destination), last_readback="not_observed")
            c.put("delivery_effect", effect, record)
            c.commit()
        exchange("PUT", payload)
        receipt = exchange("GET")
    # Store only protocol fields. No arbitrary receiver logs or identifiers.
    result = {k: receipt[k] for k in ("id", "input", "state", "cases", "verifier", "subject") if k in receipt}
    if readback:
        c.event("verdict.readback", effect, dict(project=project, receipt=digest(result)))
        return result
    terminal = result.get("state") == "sent" and action == "announce"
    if action == "announce":
        record["last_readback"] = "sent" if terminal else "waiting"
    if action == "ci":
        # Do not cache an incomplete green wrapper. An exception can land
        # trunk, but a later GET must independently attest every missing case.
        terminal = (result.get("state") in ("passed", "failed")
                    and result.get("subject") == body["subject"]
                    and result.get("verifier") == body["verifier"]
                    and isinstance(result.get("cases"), dict)
                    and all(case in result["cases"] for case in body["cases"])
                    and (result["state"] == "failed"
                         or all(result["cases"][case] == "passed" for case in body["cases"])))
    c.put(
        "delivery_effect", effect, dict(record, state="confirmed" if terminal else "waiting", receipt=result)
    )
    c.commit()
    return result


def attest(c, p, spec, manifest, *, readback=False):
    require(spec.get("no_charge") is True and spec.get("cases"), "unbounded_ci")
    subject = digest(manifest)
    body = dict(
        schema=1,
        project=p["id"],
        pins=manifest["pins"],
        artifact=manifest["artifact"],
        subject=subject,
        check=spec["id"],
        verifier=spec["verifier"],
        cases=spec["cases"],
    )
    receipt = deliver(c, p["id"], spec, "ci", body, readback=readback)
    require(
        receipt.get("subject") == subject and receipt.get("verifier") == spec["verifier"], "wrong_verifier"
    )
    cases = receipt.get("cases", {})
    require(isinstance(cases, dict) and "state" in receipt, "invalid_verdict")
    require(
        receipt["state"] in ("passed", "failed", "skipped", "inconclusive", "unavailable", "waiting"),
        "invalid_verdict",
    )
    missing = [case for case in spec["cases"] if cases.get(case) != "passed"]
    state = receipt["state"]
    if missing and state == "passed":
        state = "inconclusive"
    return dict(
        rule=spec["id"],
        state=state,
        missing=missing,
        expected=spec["cases"],
        log=canonical(receipt),
        observed=cases,
        verifier=spec["verifier"],
        effect=receipt["id"],
    )


def publish(c, a, draft):
    require(c.role == "owner" and draft["id"] == a["draft"] and draft["body"], "stale_or_empty_draft")
    project = a["project"]
    p = c.need("project", project)
    target = p["policy"].get("destinations", {}).get(a["destination"])
    audience = a.get("audience", "public")
    require(
        target
        and target["audience"] == audience
        and target["format"] == draft["format"]
        and target.get("language", "en") == draft["language"]
        and target["consent_until"] > now(),
        "destination_denied",
    )
    d = c.need("deployment", project)
    require(d.get("active") and not d.get("pending"), "not_active")
    body = dict(schema=1, format=draft["format"], audience=audience, text=draft["body"], draft=draft["id"])
    receipt = deliver(c, project, target, "announce", body, destination=a["destination"])
    require(receipt["state"] == "sent", "announcement_pending")
    if not c.get("announcement", receipt["id"]):
        c.put("announcement", receipt["id"], dict(project=project, release=d["active"],
              destination=a["destination"], target=digest(target), draft=draft["id"], state="sent"))
    return dict(sent=True, draft=draft["id"], receipt=receipt["id"])


def compensate(c, a):
    """A rollback cannot unsend an announcement. Authorize a distinct correction."""
    record = c.need("announcement", a["receipt"])
    r = c.need("release", record["release"])
    project = record["project"]
    target = c.need("project", project)["policy"].get("destinations", {}).get(record["destination"])
    require(c.role == "owner" and r["state"] == "withdrawn" and a.get("release") == r["id"]
            and target and record["target"] == digest(target) and target.get("corrections") is True
            and target["consent_until"] > now(), "correction_denied")
    if record.get("correction"):
        return record
    text = "Version " + r["manifest"]["version"] + " has been withdrawn. Check the running version for current details."
    if target.get("language") == "es":
        text = "Se retiró la versión " + r["manifest"]["version"] + ". Consulta la versión actual para más detalles."
    body = dict(schema=1, format=target["format"], audience=target["audience"], text=text,
                draft=digest([record["id"], text]), corrects=record["id"])
    receipt = deliver(c, project, target, "announce", body, destination=record["destination"])
    require(receipt["state"] == "sent", "announcement_pending")
    return c.put("announcement", record["id"], dict(record, state="corrected", correction=receipt["id"]))


def authenticate_sample(c, project, release, request):
    """Verify an observer attestation before recording a new telemetry window."""
    from ops import secret

    policy = project["policy"]["telemetry"]
    require(isinstance(policy, dict) and policy.get("source") and policy.get("credential"),
            "invalid_observer")
    audience = policy["source"]
    require(request.get("source") == audience and isinstance(request.get("signature"), str)
            and re.fullmatch(r"[0-9a-f]{64}", request["signature"]), "unsigned_telemetry")
    sample = {k: v for k, v in request.items() if k != "signature"}
    message = canonical(["millwright.telemetry.v1", c.instance, project["id"], sample])
    key = secret(c, policy["credential"], "telemetry:" + audience, project["id"])
    expected = hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()
    require(hmac.compare_digest(expected, request["signature"]), "unsigned_telemetry")
    age = policy.get("max_age", 300)
    require(type(age) is int and 0 < age <= 3600, "invalid_observer")
    timestamp = request.get("at")
    sequence = request.get("sequence")
    cursor = digest([release["id"], audience])
    last = c.get("telemetry_cursor", cursor, {})
    require(type(timestamp) is int and type(sequence) is int
            and max(release["created"], now() - age, last.get("at", 0)) <= timestamp <= now()
            and last.get("sequence", 0) < sequence <= 2**53 - 1
            and type(request.get("cohort")) is int and request["cohort"] == release["exposure"],
            "stale_telemetry")
    c.put("telemetry_cursor", cursor, dict(project=project["id"], release=release["id"],
          at=timestamp, sequence=sequence, source=audience))
