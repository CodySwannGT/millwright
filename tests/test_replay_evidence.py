"""Exercise the browser replay protocol at its subprocess boundary without starting a browser."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    import core
    import delivery_checks
    import economy_report
finally:
    sys.path.pop(0)


class BrowserEvidence(unittest.TestCase):
    binding = dict(path="app/index.html", selector="button", property="color")
    release = dict(id="r", manifest=dict(artifact="a", evidence="e", ticket="t"))
    sample = dict(light=dict(count=1, value="red"), dark=dict(count=1, value="orange"))

    def measure(self, stdout, warning="", status=0):
        package = delivery_checks.tar({"app/index.html": (0o644, b"<button>Enter</button>")})
        context = Mock(root=Path("local"))
        context.read.return_value = package

        def probe(*args, **kwargs):
            self.assertEqual(args[0], "node")
            self.assertEqual(json.loads(kwargs["stdin"])["selector"], "button")
            program = ("import sys; sys.stdout.write(sys.argv[1]); sys.stderr.write(sys.argv[2]); "
                       "sys.exit(int(sys.argv[3]))")
            return delivery_checks.cmd(sys.executable, "-ISc", program, stdout, warning, str(status), **kwargs)

        with patch.object(economy_report, "cmd", probe):
            return economy_report.measure(context, self.release, self.binding)

    def run_driver(self, driver):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            module = root / "node_modules/playwright"
            module.mkdir(parents=True)
            (module / "index.js").write_text(driver)
            context = Mock(root=root)
            context.read.return_value = delivery_checks.tar({"app/index.html": (0o644, b"<button>Enter</button>")})
            return economy_report.measure(context, self.release, self.binding)

    def test_each_theme_uses_one_selection_for_count_and_style(self):
        # A second lookup would silently bind the observation to a replacement element.
        driver = """
        global.getComputedStyle = node => ({getPropertyValue: key => node[key]});
        exports.chromium = {launch: async () => ({
          async close() {},
          async newContext({colorScheme}) {
            return {
              async route() {}, async close() {},
              async newPage() {
                let value = colorScheme === "light" ? "red" : "orange";
                const sample = () => {
                  const node = {color:value};
                  value = "replacement";
                  return node;
                };
                return {
                  async setContent() {},
                  locator: () => ({
                    count: async () => [sample()].length,
                    evaluate: async (fn, key) => fn(sample(), key),
                    evaluateAll: async (fn, key) => fn([sample()], key)
                  })
                };
              }
            };
          }
        })};
        """
        self.assertEqual(self.run_driver(driver)["render"], self.sample)

    def test_first_driver_failure_survives_browser_cleanup(self):
        driver = """
        exports.chromium = {launch: async () => ({
          async close() {throw Error("private cleanup")},
          async newContext({colorScheme}) {
            return {
              async route() {}, async close() {},
              async newPage() {
                return {
                  async setContent() {},
                  locator: () => ({evaluateAll: async () => {
                    if (colorScheme === 'light') return {count:1,value:'red'};
                    throw Object.assign(Error("private selection"), {name:"TimeoutError"});
                  }})
                };
              }
            };
          }
        })};
        """
        with self.assertRaises(core.Error) as exc:
            self.run_driver(driver)
        self.assertEqual(exc.exception.code, "executor_failed")
        self.assertEqual(str(exc.exception), "Browser replay timeout at dark.selection")

    def test_malformed_diagnostics_cannot_label_a_failure(self):
        token = "Browser replay error at light.content"
        for text, status in ((token + "\n", 1), (token + " private", 1), (token, 2), ("", 1)):
            with self.subTest(status=status), self.assertRaises(core.Error) as exc:
                self.measure(text, token, status)
            self.assertEqual(exc.exception.code, "executor_failed")
            self.assertEqual(str(exc.exception), f"Browser replay exited with status {status}")

    def test_warning_does_not_change_either_observed_theme(self):
        clean = self.measure(json.dumps(self.sample))
        self.assertEqual(clean["render"], self.sample)
        message = "diagnostic outside the response\n"
        noisy = self.measure(json.dumps(self.sample), message)
        self.assertEqual(noisy.pop("stderr"), dict(bytes=len(message), sha256=core.digest(message.encode())))
        self.assertEqual(noisy, clean)
        self.assertNotIn(message.strip(), json.dumps(noisy))

    def test_stderr_cannot_supply_a_missing_response_or_override_failure(self):
        for out, warning, status, reason in (
            ("", json.dumps(self.sample), 0, "invalid_sample"),
            (json.dumps(self.sample), "private browser error", 1, "executor_failed"),
            ("not a result", "private browser error", 0, "invalid_sample"),
        ):
            with self.subTest(status=status, reason=reason):
                with self.assertRaises(core.Error) as exc:
                    self.measure(out, warning, status)
                self.assertEqual(exc.exception.code, reason)
                self.assertNotIn(warning, str(exc.exception))
                self.assertNotIn("not a result", str(exc.exception))

    def test_repeated_fields_and_trailing_output_do_not_count(self):
        value = json.dumps(self.sample)
        for bad in (value.replace('"count": 1', '"count": 0, "count": 1'),
                    value.replace('"dark":', '"dark": {}, "dark":'), value + "\nwarning"):
            with self.subTest(bad=bad):
                with self.assertRaises(core.Error) as exc:
                    self.measure(bad)
                self.assertEqual(exc.exception.code, "invalid_sample")

    def test_incomplete_or_ambiguous_evidence_cannot_supply_a_design_value(self):
        for bad in ({}, {"light": self.sample["light"]}, dict(self.sample, dark=None),
                    dict(self.sample, dark=dict(count=True, value="orange")),
                    dict(self.sample, dark=dict(count=1, value=["orange"]))):
            with self.subTest(bad=bad):
                with self.assertRaises(core.Error) as exc:
                    self.measure(json.dumps(bad))
                self.assertEqual(exc.exception.code, "invalid_sample")
        for count, value in [(0, None), (2, None), (1, "")]:
            with self.subTest(count=count):
                with self.assertRaises(core.Error) as exc:
                    self.measure(json.dumps(dict(self.sample, dark=dict(count=count, value=value))))
                self.assertEqual(exc.exception.code, "unavailable_surface")


class DetectionEvidence(unittest.TestCase):
    binding = dict(path="app/index.html", selector="button", property="color")
    manifest = dict(project="p", candidate="c", artifact="a", ticket="t", run="r", evidence=["e"], verifier="v")
    rule = dict(selector="button", property="color", light="red", dark="purple")

    def proof(self, *rules):
        screens = [dict(colorScheme=theme, themeChecks=[
            dict(selector=r["selector"], property=r["property"], value=r[theme]) for r in rules
        ]) for theme in ("light", "dark")]
        return dict(passed=True, run="r", verifier="v", evidence=["e"], manifest=self.manifest,
                    integrated=dict(ui=dict(evidence=screens)))

    def explain(self, proof, *rules, binding=None):
        return economy_report._detector(
            proof, self.manifest, binding or self.binding, "dark", "red", rules
        )["detection"]

    def test_unrelated_assertions_do_not_cover_the_requested_surface(self):
        for rules in ([], [dict(self.rule, selector="header")], [dict(self.rule, property="display")]):
            with self.subTest(rules=rules):
                self.assertEqual(self.explain(self.proof(*rules), *rules),
                                 dict(kind="missing_assertion", run="r", theme="dark", expected="red"))
        other = dict(self.binding, path="app/other.html")
        self.assertEqual(self.explain(self.proof(self.rule), self.rule, binding=other)["kind"], "missing_assertion")

    def test_checked_value_separates_a_conflict_from_a_replay_difference(self):
        extra = dict(self.rule, selector="header")
        for value, kind in [("purple", "conflicting_assertion"), ("red", "replay_difference")]:
            rule = dict(self.rule, dark=value)
            self.assertEqual(self.explain(self.proof(extra, rule), extra, rule),
                             dict(kind=kind, run="r", theme="dark", expected="red", checked=value, declared=value))

    def test_only_the_original_successful_verification_can_explain_a_miss(self):
        proof = self.proof(self.rule)
        for key in ("run", "verifier", "evidence", "artifact", "ticket", "project", "candidate"):
            with self.subTest(key=key):
                changed = dict(proof, **{key: "other"}) if key in proof else dict(
                    proof, manifest=dict(self.manifest, **{key: "other"})
                )
                self.assertEqual(self.explain(changed, self.rule)["kind"], "unconfirmed")
        for bad in (None, dict(proof, passed=False), dict(proof, integrated=None), self.proof(),
                    self.proof(dict(self.rule, dark="red"))):
            self.assertEqual(self.explain(bad, self.rule)["kind"], "unconfirmed")

    def test_missing_or_ambiguous_theme_evidence_is_inconclusive(self):
        proof = self.proof(self.rule)
        light, dark = proof["integrated"]["ui"]["evidence"]
        for screens in ([light], [light, dark, dark], [dict(colorScheme="dark")], [None]):
            proof["integrated"]["ui"]["evidence"] = screens
            self.assertEqual(self.explain(proof, self.rule)["kind"], "unconfirmed")
        duplicate = (self.rule, self.rule)
        self.assertEqual(self.explain(self.proof(*duplicate), *duplicate)["kind"], "unconfirmed")
