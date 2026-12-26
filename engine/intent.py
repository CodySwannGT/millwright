"""Resolve the known parts of a project decision before asking its owner."""

import intent_sources
import scopes
from core import digest, now, require, safe


def check_rules(command):
    return {arg["decision"] for arg in command.get("argv", []) if isinstance(arg, dict)}


def applicable(policy, ticket, command):
    """A ticket can expand a decision boundary but cannot opt out of a protected input."""
    rules = check_rules(command)
    if not rules or command["id"] in policy.get("required", []) or rules.intersection(ticket["rules"]):
        return True
    scope = ticket["scope"]
    for rule in rules:
        definition = policy.get("intent", {}).get(rule)
        if not definition:
            return True
        for field in definition["fields"].values():
            for src in field.get("sources", []):
                if scopes.matches(src["repo"] + "/" + src["path"], scope):
                    return True
    if paths := command.get("applies_to"):
        return scopes.overlaps(scope, paths)
    # Plain text and other document formats can be runtime inputs.
    return True


def document_scope(scope):
    return bool(scope) and all(name.lower().endswith((".svg", ".md", ".txt", ".rst")) for name in scope)


def validate(c, project, policy):
    if "code_review" in policy:
        import code_review
        code_review.policy(policy)
    if "execution" in policy:
        import execution
        execution.validate(policy["execution"])
    for command in policy.get("checks", []):
        for index, arg in enumerate(command.get("argv", [])):
            if isinstance(arg, dict):
                require(index and set(arg) == {"decision", "field"} and safe(arg["decision"])
                        and safe(arg["field"]), "invalid_check_binding")
        if "applies_to" in command:
            paths = command["applies_to"]
            require(isinstance(paths, list) and paths and all(isinstance(x, str) and x for x in paths)
                    and check_rules(command), "invalid_check_scope")
    rules = policy.get("intent", {})
    require(isinstance(rules, dict) and len(rules) <= 64, "invalid_intent")
    for rule, spec in rules.items():
        safe(rule)
        require(isinstance(spec, dict) and set(spec) == {"scope", "audience", "fields"}, "invalid_intent")
        scope, audience, fields = spec["scope"], spec["audience"], spec["fields"]
        require(isinstance(scope, str) and scope.strip() and scope.isprintable() and len(scope) <= 256,
                "invalid_intent")
        require(isinstance(audience, list) and 0 < len(audience) <= 64 and all(safe(x) for x in audience)
                and len(set(audience)) == len(audience), "invalid_intent")
        require(isinstance(fields, dict) and 0 < len(fields) <= 64, "invalid_intent")
        for name, field in fields.items():
            safe(name)
            intent_sources.validate(field)
        require(sum(len(f.get("sources", [])) for f in fields.values()) <= 128, "invalid_intent")
        # Decision IDs in this journal are instance-wide.
        for p in c.all("project"):
            require(p["id"] == project or rule not in p["policy"].get("intent", {}), "scope")
        d = c.get("decision", rule)
        require(not d or (d["project"] == project and d["scope"] == scope), "scope")
        for q in c.all("question"):
            if q["state"] == "pending" and q["rule"] == rule:
                require(q["project"] == project and (q.get("discovery") or
                        (q["audience"] == audience and q["scope"] == scope and
                         set(q["fields"]) <= set(fields))), "pending_decision")


def known(spec, decision):
    if not decision or decision["scope"] != spec["scope"]:
        return {}
    values = decision.get("answer") or {}
    return {k: values[k] for k, f in spec["fields"].items()
            if intent_sources.valid(f["type"], values.get(k))
            and decision.get("labels", {}).get(k, f["label"]) == f["label"]}


def pending(c, project, rule):
    return [q for q in c.all("question") if q["project"] == project and q["rule"] == rule
            and q["state"] == "pending"]


def consistent(q, spec, report):
    if q.get("discovery") == report["discovery"]:
        return True
    # Pre-content-pin questions can migrate at their original revision.
    legacy = [{k: v for k, v in row.items() if k != "content"} for row in report["observations"]]
    return q.get("discovery") == digest([spec, report["base"], legacy])


def inspect(c, project, rule):
    import knowledge

    spec = project["policy"].get("intent", {}).get(safe(rule))
    pid = project["id"]
    if not spec:
        return dict(project=pid, rule=rule, configured=False)
    tickets = sorted(t["id"] for t in c.all("ticket") if t["project"] == pid and rule in t["rules"]
                     and t["state"] not in ("cancelled", "rejected", "completed") and not t.get("external_closed"))
    active = knowledge.governing(c, rule, pid)
    latest = c.get("decision", rule, {})
    fields = spec["fields"]
    evidence = intent_sources.observations(project, fields)
    base = latest.get("rev", 0)
    # Keep the observed commit for audit. Only a successful read can
    # substitute a more precise content pin for the entire commit.
    pins = [{k: v for k, v in row.items() if k != "revision" or "content" not in row}
            for row in evidence]
    fingerprint = digest([spec, base, pins])
    q = next(iter(pending(c, pid, rule)), None)
    values = known(spec, active)
    pins_report = dict(discovery=fingerprint, observations=evidence, base=base)
    if q and consistent(q, spec, pins_report):
        values.update(q["partial"])
    options = {k: sorted({item["value"] for item in evidence if item["field"] == k and "value" in item})
               for k in fields}
    return dict(project=pid, rule=rule, configured=True, scope=spec["scope"], tickets=tickets, decision=active,
                scheduled=latest.get("effective", 0) > now(), options=options, **pins_report,
                conflicting=[k for k, vs in options.items() if len(vs) > 1], known=values,
                missing=sorted(set(fields) - values.keys()), question=q)


def draft(spec, report, partial):
    fields = spec["fields"]
    missing = [k for k in report["missing"] if k not in partial]
    options = {k: report["options"][k] for k in missing}
    # Keep raw repository text, paths and customer data out of chat.
    parts = [report["scope"] + "."]
    for k in missing:
        if len(options[k]) > 1:
            parts.append(f"Sources disagree on {k} ({len(options[k])} distinct values).")
        parts.append(fields[k]["label"])
    conflicts = [k for k, values in options.items() if len(values) > 1]
    advice = ("Test each observed alternative for " + ", ".join(conflicts) +
              " against the intended outcome before changing the linked work."
              if conflicts else "Confirm the remaining choices and reuse them for all linked work.")
    return dict(fields=missing, question=" ".join(parts), options=options, recommendation=advice,
                tickets=report["tickets"], partial=partial, discovery=report["discovery"],
                evidence=report["observations"])


def save(c, key, obj):
    q = c.put("question", key, obj, obj.get("rev", 0))
    c.event("decision.required", key, q)
    return q


def reconcile(c, project, rules=None):
    specs = project["policy"].get("intent", {})
    pid = project["id"]
    for rule in sorted(specs if rules is None else set(rules)):
        spec = specs.get(rule)
        qs = pending(c, pid, rule)
        if not spec:
            for q in qs:
                if q.get("discovery"):
                    c.put("question", q["id"], dict(q, state="superseded"), q["rev"])
            continue
        if not qs and not any(t["project"] == pid and rule in t["rules"] for t in c.all("ticket")):
            continue
        report = inspect(c, project, rule)
        q = report["question"]
        if q and not q.get("discovery"):
            continue  # Explicit reconsideration has its own question and audience.
        if report["scheduled"] or not report["tickets"] or not report["missing"]:
            if q:
                c.put("question", q["id"], dict(q, state="superseded"), q["rev"])
            continue
        key = digest(["intent", pid, rule, report["base"]])
        if q and q["id"] != key:
            c.put("question", q["id"], dict(q, state="superseded"), q["rev"])
            q = None
        partial = q["partial"] if q and consistent(q, spec, report) else {}
        data = draft(spec, report, partial)
        if q and q["discovery"] == report["discovery"]:
            data["evidence"] = q["evidence"]
        if q and all(q[k] == v for k, v in data.items()):
            continue
        save(c, key, dict(project=pid, rule=rule, scope=spec["scope"], audience=spec["audience"],
                          state="pending", issuer=c.actor, base=report["base"],
                          rev=c.get("question", key, {}).get("rev", 0), **data))


def answer(c, project, q, a):
    """Return a complete decision input, or a narrower pending question."""
    import knowledge

    key = q["rule"]
    spec = project["policy"].get("intent", {}).get(key)
    require(spec and q["audience"] == spec["audience"] and q["scope"] == spec["scope"], "scope")
    values = a.get("answer")
    fields = spec["fields"]
    require(isinstance(values, dict) and values and set(values) <= set(q["fields"])
            and all(k in fields and intent_sources.valid(fields[k]["type"], v) for k, v in values.items()),
            "invalid_answer")
    existing = known(spec, knowledge.governing(c, key, project["id"]))
    if q.get("discovery"):
        report = inspect(c, project, key)
        require(consistent(q, spec, report) and report["tickets"] == q["tickets"],
                "stale_evidence")
        partial = {**q["partial"], **values}
        if set(q["fields"]) - values.keys():
            require(not a.get("effective") and not a.get("withdraw"), "incomplete")
            updated = save(c, q["id"], dict(q, **draft(spec, report, partial)))
            return None, updated
        values = partial
    else:
        require(set(q["fields"]) == values.keys(), "incomplete")
    result = {**existing, **values}
    require(set(result) == fields.keys() and not a.get("withdraw"), "incomplete")
    return result, None
