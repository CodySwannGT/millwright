"""Give a replacement worker the history of its draft, without transferring authority."""

import json

from core import Error, digest


def earlier_failure(c, ticket, attempt):
    """Recheck the old brief's references. Never send the old brief or verifier output."""
    try:
        old = json.loads(c.read(attempt["context"]))
    except (Error, ValueError, OSError):
        return {"prior_context_unavailable": True}
    if not isinstance(old, dict) or not isinstance(old.get("work"), dict) or old["work"].get("id") != ticket["id"]:
        return {"prior_context_unavailable": True}
    previous = old.get("prior_failure")
    if (not isinstance(previous, dict) or not isinstance(previous.get("candidate"), str)
            or not isinstance(previous.get("run"), str)):
        return {}
    proof = c.get("proof", previous["candidate"])
    if (not proof or proof["ticket"] != ticket["id"] or proof["project"] != ticket["project"]
            or proof["candidate"] != previous["candidate"] or proof["run"] != previous["run"]
            or proof["state"] != "failed" or proof["passed"]):
        return {}
    return {"earlier_failure": {"candidate": proof["candidate"], "run": proof["run"]}}


def external_wait(c, ticket, pins):
    """Only describe the last assignment's saved work and the exact check it awaited."""
    key, wait = ticket.get("checkpoint"), ticket.get("wait")
    if not (isinstance(key, str) and wait and ticket.get("last_attempt")):
        return {}
    saved = c.get("checkpoint", key)
    if (not saved or saved["ticket"] != ticket["id"] or saved["attempt"] != ticket["last_attempt"]
            or wait["project"] != ticket["project"] or saved["digest"] != digest(saved["files"])):
        return {}
    attempt = c.get("attempt", saved["attempt"])
    if (not attempt or attempt["ticket"] != ticket["id"] or attempt["state"] != "waiting"
            or saved["context"] != attempt["context"]):
        return {}
    source = saved["bases"]
    cid = saved.get("candidate")
    if cid:
        candidate = c.get("candidate", cid)
        if (not candidate or candidate["ticket"] != ticket["id"] or candidate["project"] != ticket["project"]
                or candidate["attempt"] != attempt["id"]):
            return {}
        source = candidate["pins"]
    if source.get(wait["repo"]) != wait["commit"]:
        return {}
    history = dict(id=key, digest=saved["digest"], candidate=cid, verification_required=True,
                   intent_changed=attempt["intent"] != pins or ticket.get("version", 0) != attempt["version"],
                   **earlier_failure(c, ticket, attempt))
    receipt = digest(wait)
    callback = c.get("callback", receipt)
    if callback and all(callback.get(k) == v for k, v in wait.items()):
        history["prior_check"] = dict(receipt=receipt, commit=wait["commit"], number=wait["number"],
                                      result=callback["result"])
    return {"checkpoint": history}
