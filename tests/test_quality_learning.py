"""Exercise policy decisions on actual compiler and lint results using local unit test fixtures."""

import ast
import hashlib
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from time import perf_counter_ns

ENGINE = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE))
try:
    import delivery_checks
    import quality_learning as review
finally:
    sys.path.pop(0)


def sha(body):
    return hashlib.sha256(body).hexdigest()


def measure(key, phase, *, compiler_required=False, invalid=False):
    # Trailing spaces on a line continuation are a syntax error. The same bytes
    # in this multiline fixture are required data. Never execute the source.
    literal = f"note-{key}   \n"
    source = (f"value = {len(key)} + \\   \n    7\n" if invalid else f'payload = """{literal}"""\n').encode()
    start = perf_counter_ns()
    report = delivery_checks.scan({"app.py": (0o644, source)}, {})
    seconds = (perf_counter_ns() - start) / 1e9
    findings = [r for r in report["findings"] if r["rule"] == "format"]
    if len(findings) != 1:
        raise AssertionError(report)
    # A different oracle from the whitespace scanner checks the exact data and syntax.
    origin = perf_counter_ns()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        defects = ["invalid-continuation-" + key]
    else:
        if ast.literal_eval(tree.body[0].value) != literal:
            raise AssertionError("source did not preserve protected bytes")
        defects = []
    elapsed = (perf_counter_ns() - origin) / 1e9
    return dict(
        case=key,
        phase=phase,
        revision=sha(source),
        policy=sha(b"fixture-contract"),
        evaluator=sha(Path(delivery_checks.__file__).read_bytes()),
        findings=findings,
        defects=defects,
        covered=defects if compiler_required else [],
        seconds=seconds,
        full_seconds=seconds,
        review_seconds=elapsed if not defects else None,
    )


class QualityLearning(unittest.TestCase):
    def setUp(self):
        self.history = measure("history", "history")
        self.holdout = measure("unseen", "holdout")
        self.duplicate = measure("known-error", "holdout", compiler_required=True, invalid=True)
        self.spec = dict(
            rule="format",
            policy=self.history["policy"],
            evaluator=self.history["evaluator"],
            revision=3,
            protected=False,
            required_cases=["known-error"],
            min_holdout=2,
        )
        self.rows = [self.history, self.holdout, self.duplicate]
        self.decision = review.evaluate(self.spec, self.rows)

    def test_paired_protection(self):
        self.assertEqual(self.decision["verdict"], "retire", self.decision)
        m = self.decision["metrics"]
        self.assertEqual((m["defects"], m["additionally_covered"], m["unique_defects"]), (1, 1, 0))
        self.assertEqual((m["false_positives"], m["holdout"]["false_positives"]), (2, 1))
        self.assertEqual(m["review_samples"], 2)
        self.assertGreater(m["review_seconds"], 0)
        self.assertGreater(m["pack_seconds"], 0)
        self.assertIsNone(m["saved_seconds"])
        # A late defect that currently has no independently required catch prevents removal.
        missed = measure("uncovered", "holdout", invalid=True)
        result = review.evaluate(self.spec, self.rows + [missed])
        self.assertEqual(result["verdict"], "keep")
        self.assertEqual(result["metrics"]["unique_defects"], 1)

    def test_protected_and_insufficient(self):
        for spec, rows, reason in [
            (dict(self.spec, protected=True), self.rows, "protected_rule"),
            (self.spec, self.rows[:-1], "missing_required_case"),
            (self.spec, self.rows[1:], "missing_history"),
            (dict(self.spec, min_holdout=3), self.rows, "insufficient_holdout"),
            (dict(self.spec, max_loss_upper=0.1), self.rows, "loss_uncertain"),
            (dict(self.spec, min_review_seconds=600), self.rows, "review_floor"),
            (self.spec, [dict(self.history, defects=None), *self.rows[1:]], "ungraded_findings"),
            (self.spec, [*self.rows, dict(self.history, case="replay", phase="holdout")], "holdout_leakage"),
            (self.spec, [*self.rows, dict(self.holdout, case="duplicate")], "repeated_source"),
            (self.spec, [*self.rows, dict(self.holdout, review_seconds=5)], "conflicting_case"),
        ]:
            with self.subTest(reason=reason):
                result = review.evaluate(spec, rows)
                self.assertNotEqual(result["verdict"], "retire", result)
                self.assertEqual(result["reason"], reason)
        self.assertAlmostEqual(self.decision["metrics"]["holdout"]["loss_upper_95"], 1 - 0.05**0.5)

    def test_paired_timing_required_to_claim_compute_savings(self):
        # Controlled timing inputs isolate accounting logic. Actual scanner costs above vary by machine.
        examples = [
            measure("a", "history", invalid=True, compiler_required=True),
            measure("long-name", "holdout", invalid=True, compiler_required=True),
            self.duplicate,
        ]
        result = review.evaluate(self.spec, examples)
        self.assertEqual(result["reason"], "no_measured_benefit")
        examples = [dict(r, full_seconds=0.9, without_seconds=0.6) for r in examples]
        result = review.evaluate(self.spec, examples)
        self.assertEqual(result["reason"], "paired_compute_reduction")
        self.assertAlmostEqual(result["metrics"]["holdout"]["saved_seconds"], 0.6)
        examples[-1]["without_seconds"] = 1.1
        self.assertEqual(review.evaluate(self.spec, examples)["verdict"], "inconclusive")

    def test_replay_integrity(self):
        by_source = dict(self.spec, required_cases=[self.duplicate["revision"]])
        self.assertEqual(review.evaluate(by_source, self.rows)["verdict"], "retire")
        baseline = deepcopy(self.rows)
        rows = [review.observe(self.spec, r) for r in reversed(self.rows)]
        self.assertEqual(review.evaluate(self.spec, rows + [self.duplicate]), self.decision)
        self.assertEqual(self.rows, baseline)
        bad = deepcopy(self.decision)
        bad["metrics"]["false_positives"] = 1000
        self.assertEqual(review.monitor(self.spec, bad, [])["reason"], "decision_changed")
        for field in ("policy", "evaluator"):
            stale = dict(self.spec, **{field: sha(b"drift")})
            self.assertEqual(review.monitor(stale, self.decision, [])["verdict"], "rollback")
            self.assertEqual(review.evaluate(stale, self.rows)["verdict"], "inconclusive")
        self.assertEqual(
            review.monitor(dict(self.spec, revision=4), self.decision, [])["verdict"], "rollback"
        )
        for bad in (
            {"findings": [], "defects": ["false"]},
            {"seconds": float("inf")},
            {"seconds": False},
            {"full_seconds": -1},
            {"complete": False},
            {"covered": ["phantom"]},
            {"revision": "unknown"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    review.observe(self.spec, dict(self.history, **bad))
                self.assertEqual(
                    review.evaluate(self.spec, [*self.rows, dict(self.history, **bad)])["verdict"],
                    "inconclusive",
                )

    def test_reversal(self):
        def watch(rows, **kwargs):
            return review.monitor(self.spec, self.decision, rows, **kwargs)

        self.assertEqual(watch(self.rows)["verdict"], "continue")
        self.assertEqual(watch([], manual=True)["reason"], "manual")
        self.assertEqual(watch([], snapshot=True)["reason"], "missing_evidence")
        self.assertEqual(watch(self.rows[1:])["verdict"], "rollback")
        self.assertEqual(watch([dict(self.history, review_seconds=0)])["reason"], "evidence_changed")
        corrected = dict(self.history, reference=sha(b"corrected independent report"))
        self.assertEqual(watch([corrected])["reason"], "evidence_changed")
        safe = measure("recent", "live")
        self.assertEqual(watch([safe])["verdict"], "continue")
        self.assertEqual(watch([dict(safe, defects=None)])["pending"], ["recent"])
        live = measure("new-defect", "live", invalid=True)
        self.assertEqual(watch([live])["reason"], "unique_detection")
        self.assertEqual(watch([dict(safe, findings=[], escapes=["confirmed"])])["verdict"], "rollback")


class PackReplay(unittest.TestCase):
    def test_real_shadow_catch(self):
        """Different outcomes with identical analyzer conclusions on unseen input."""
        import inspect
        import textwrap

        sys.path.insert(0, str(ENGINE))
        try:
            import quality_packs
        finally:
            sys.path.pop(0)

        # These locally authored fixtures intentionally use the same broad handler.
        # A missed optional diagnostic is allowed. A lost booking is a real defect.
        def cache(save, record):
            try:
                record("cache miss")
            except Exception:
                pass
            save("booked")

        def metric(save, record):
            save("booked")
            try:
                record("queue length")
            except Exception:
                pass

        def loss(save, record):
            try:
                record("queue wait")
                save("booked")
            except Exception:
                pass

        def unavailable(_):
            raise TimeoutError("synthetic telemetry outage")

        spec = dict(
            rule="py.silent-exception",
            protected=False,
            revision=1,
            policy=sha(b"best-effort"),
            evaluator=sha(Path(quality_packs.__file__).read_bytes()),
        )
        rows = []
        for function, phase in ((cache, "history"), (metric, "holdout"), (loss, "live")):
            source = textwrap.dedent(inspect.getsource(function)).encode()
            start = perf_counter_ns()
            findings = quality_packs.run("python", {"booking.py": source})
            seconds = (perf_counter_ns() - start) / 1e9
            self.assertEqual([x["rule"] for x in findings], [spec["rule"]])
            actual = []
            function(actual.append, unavailable)
            rows.append(
                dict(
                    case=function.__name__,
                    phase=phase,
                    policy=spec["policy"],
                    evaluator=spec["evaluator"],
                    revision=sha(source),
                    seconds=seconds,
                    full_seconds=seconds,
                    findings=findings,
                    defects=[] if actual == ["booked"] else ["lost-booking"],
                )
            )
        decision = review.evaluate(spec, rows[:2])
        self.assertEqual(decision["verdict"], "retire")
        self.assertEqual(decision["metrics"]["false_positives"], 2)
        self.assertEqual(review.monitor(spec, decision, rows)["defects"], ["lost-booking"])
        self.assertEqual(review.evaluate(spec, rows)["verdict"], "keep")
