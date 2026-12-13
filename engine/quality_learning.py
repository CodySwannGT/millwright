"""Pure, deterministic review of a proposed one-rule ablation.

The controller owns the policy, source identities, oracle labels and authorization.
No candidate-supplied verdict, finding severity or runtime can grant retirement.
"""

import hashlib
import json
import math
import re


def _require(ok, code):
    if not ok:
        raise ValueError(code)


def _hash(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _number(n):
    return type(n) in (int, float) and 0 <= n < math.inf


def _identifier(s):
    return isinstance(s, str) and bool(s.strip())


def _strings(values):
    _require(isinstance(values, list) and all(map(_identifier, values)), "invalid_ids")
    _require(len(values) == len(set(values)), "duplicate_ids")
    return sorted(values)


def _policy(spec):
    _require(isinstance(spec, dict) and _identifier(spec.get("rule")), "invalid_rule")
    _require(type(spec.get("protected")) is bool, "missing_protection")
    _require(type(spec.get("revision")) is int and spec["revision"] >= 0, "invalid_policy_revision")
    for name in ("policy", "evaluator"):
        _require(
            isinstance(spec.get(name), str) and re.fullmatch("[0-9a-f]{64}", spec[name]), "invalid_" + name
        )
    n = spec.get("min_holdout", 1)
    _require(type(n) is int and n >= 1, "invalid_min_holdout")
    _require(_number(spec.get("min_review_seconds", 0)), "invalid_review_floor")
    maximum = spec.get("max_loss_upper", 1)
    _require(_number(maximum) and maximum <= 1, "invalid_loss_tolerance")
    return _hash(dict(spec, required_cases=_strings(spec.get("required_cases", []))))


def observe(spec, row):
    """Validate one independently captured measurement. Absence of grading is explicit."""
    _policy(spec)
    _require(isinstance(row, dict) and _identifier(row.get("case")), "invalid_case")
    _require(row.get("phase") in ("history", "holdout", "live"), "invalid_phase")
    _require(row.get("rule", spec["rule"]) == spec["rule"], "wrong_rule")
    for k in ("policy", "evaluator"):
        _require(row.get(k) == spec[k], k + "_drift")
    rev = row.get("revision")
    _require(isinstance(rev, str) and re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", rev), "invalid_source")
    _require(row.get("complete", True) is True, "incomplete_run")
    findings = row.get("findings")
    _require(isinstance(findings, list), "missing_findings")
    for f in findings:
        _require(isinstance(f, dict) and f.get("rule") == spec["rule"], "wrong_rule")
        _require(
            _identifier(f.get("path")) and type(f.get("line")) is int and f["line"] >= 0, "invalid_finding"
        )
    result = dict(
        case=row["case"],
        phase=row["phase"],
        rule=spec["rule"],
        revision=rev,
        policy=row["policy"],
        evaluator=row["evaluator"],
        findings=sorted(findings, key=_hash),
    )
    if "reference" in row:
        _require(_identifier(row["reference"]), "invalid_reference")
        result["reference"] = row["reference"]
    for key in ("seconds", "full_seconds", "without_seconds", "review_seconds"):
        value = row.get(key)
        if key in ("seconds", "full_seconds") or value is not None:
            _require(_number(value), "invalid_" + key)
        result[key] = value
    defects = row.get("defects")
    if defects is not None:
        defects = _strings(defects)
        _require(len(defects) <= len(findings), "more_defects_than_findings")
    covered = _strings(row.get("covered", []))
    _require(set(covered).issubset(defects or []), "unsupported_coverage")
    # External corrections can also identify an escape after a rule stops running.
    result.update(defects=defects, covered=covered, escapes=_strings(row.get("escapes", [])))
    return result


def _unique(rows):
    """Retries never increase sample size. One source cannot train and test."""
    cases = {}
    sources = {}
    for r in rows:
        key = r["case"]
        if key in cases:
            _require(_hash(cases[key]) == _hash(r), "conflicting_case")
            continue
        rev = r["revision"]
        if rev in sources:
            _require(sources[rev] == r["phase"], "holdout_leakage")
            raise ValueError("repeated_source")
        sources[rev] = r["phase"]
        cases[key] = r
    return [cases[k] for k in sorted(cases)]


def _lost(row):
    return set(row["escapes"]) | (set(row["defects"] or []) - set(row["covered"]))


def _metrics(rows):
    known = [r for r in rows if r["defects"] is not None]
    paired = [r for r in rows if r["without_seconds"] is not None]
    findings = sum(len(r["findings"]) for r in rows)
    graded = sum(len(r["findings"]) for r in known)
    real = sum(len(r["defects"]) for r in known)
    exposed = sum(bool(_lost(r)) for r in rows)
    useful = sum(bool(r["findings"]) for r in known)
    avoided = [r["review_seconds"] for r in known if r["review_seconds"] is not None and r["findings"]]
    return dict(
        cases=len(rows),
        firing_cases=useful,
        findings=findings,
        ungraded=findings - graded,
        defects=real,
        additionally_covered=sum(len(r["covered"]) for r in rows),
        unique_defects=len(set().union(*(_lost(r) for r in rows))),
        exposed_cases=exposed,
        false_positives=graded - real,
        false_discovery_fraction=(graded - real) / graded if graded else None,
        review_samples=len(avoided),
        review_seconds=math.fsum(avoided) if avoided else None,
        pack_seconds=math.fsum(r["seconds"] for r in rows),
        full_seconds=math.fsum(r["full_seconds"] for r in rows),
        paired_scans=len(paired),
        saved_seconds=math.fsum(r["full_seconds"] - r["without_seconds"] for r in paired) if paired else None,
        # One-sided 95% exact binomial upper bound after zero observed losses.
        # Only independently sampled, graded firing cases count.
        loss_upper_95=-math.expm1(math.log(0.05) / useful) if useful and not exposed else None,
    )


def _verdict(spec, rows, metrics):
    if spec["protected"]:
        return "keep", "protected_rule"
    if metrics["exposed_cases"]:
        return "keep", "unique_detection"
    if metrics["ungraded"]:
        return "inconclusive", "ungraded_findings"
    # Content hashes can be pinned before the case ID incorporating the policy exists.
    observed = {value for r in rows for value in (r["case"], r["revision"])}
    if set(spec.get("required_cases", [])) - observed:
        return "inconclusive", "missing_required_case"
    if not metrics["history"]["firing_cases"]:
        return "inconclusive", "missing_history"
    hold = metrics["holdout"]
    if hold["firing_cases"] < spec.get("min_holdout", 1):
        return "inconclusive", "insufficient_holdout"
    if hold["loss_upper_95"] > spec.get("max_loss_upper", 1):
        return "inconclusive", "loss_uncertain"
    if spec.get("min_review_seconds") and (hold["review_seconds"] or 0) < spec["min_review_seconds"]:
        return "inconclusive", "review_floor"
    # Prefer observed removal of a false alert to a forecast of time saved.
    if hold["false_positives"]:
        return "retire", "avoidable_false_positives"
    if (hold["review_seconds"] or 0) > 0:
        return "retire", "avoidable_review"
    if hold["paired_scans"] == hold["cases"] and all(
        r["without_seconds"] < r["full_seconds"] for r in rows if r["phase"] == "holdout"
    ):
        return "retire", "paired_compute_reduction"
    return "inconclusive", "no_measured_benefit"


def evaluate(spec, rows):
    """Recommend only. Activation requires a fresh controller-side comparison."""
    try:
        binding = _policy(spec)
        samples = _unique([observe(spec, row) for row in rows])
        metrics = _metrics(samples)
        for phase in ("history", "holdout", "live"):
            metrics[phase] = _metrics([r for r in samples if r["phase"] == phase])
        verdict, reason = _verdict(spec, samples, metrics)
        evidence = {row["case"]: _hash(row) for row in samples}
        return dict(
            rule=spec["rule"],
            verdict=verdict,
            reason=reason,
            metrics=metrics,
            evidence=evidence,
            binding=binding,
            proof=_hash([binding, evidence, metrics, verdict, reason]),
        )
    except (ValueError, TypeError, OverflowError) as exc:
        return dict(verdict="inconclusive", reason=str(exc), metrics={}, evidence={})


def monitor(spec, decision, rows, manual=False, snapshot=False):
    """Check an existing retirement against a fresh snapshot or additional live records."""

    def rollback(reason, **extra):
        return dict(verdict="rollback", reason=reason, **extra)

    if manual:
        return rollback("manual")
    try:
        if decision.get("verdict") != "retire" or spec["protected"]:
            return rollback("retirement_not_permitted")
        if decision["binding"] != _policy(spec) or decision.get("rule") != spec["rule"]:
            return rollback("policy_or_evaluator_drift")
        evidence = decision["evidence"]
        expected = _hash([decision["binding"], evidence, decision["metrics"], "retire", decision["reason"]])
        if decision["proof"] != expected:
            return rollback("decision_changed")
        seen = set()
        pending = set()
        for raw in rows:
            row = observe(spec, raw)
            key = row["case"]
            seen.add(key)
            snapshot |= row["phase"] != "live"
            if _lost(row):
                return rollback("unique_detection", case=key, defects=sorted(_lost(row)))
            if key in evidence and evidence[key] != _hash(row):
                return rollback("evidence_changed", case=key)
            if row["findings"] and row["defects"] is None:
                pending.add(key)
        if snapshot and set(evidence) - seen:
            return rollback("missing_evidence")
        return dict(
            verdict="continue",
            reason="pending_labels" if pending else "no_observed_loss",
            pending=sorted(pending),
        )
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        return rollback("invalid_evidence", detail=str(exc))
