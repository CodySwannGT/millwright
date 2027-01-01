"""What was wrong in a project before a ticket began does not stop that ticket. What the ticket adds does."""
import json
import unittest
from unittest.mock import patch

import test_faults as shared
from test_control import git, patch as diff, repo

import delivery
import delivery_baseline
import delivery_checks

OLD = {  # One file for each rule that looks at the source itself.
    "app.js": "let a = 1; \nlet b = 2;\n",
    "notes.txt": "<<<<<<< ours\n",
    "old.py": "print 'hello'\n",
    "count.py": "count: int = 'wrong'\n",
    "package-lock.json": json.dumps(dict(lockfileVersion=1, dependencies={})),
}
RULES = {"web/app.js": "format", "web/notes.txt": "conflict", "web/old.py": "syntax", "web/count.py": "type",
         "web/package-lock.json": "manifest"}


def rules(findings):
    return {f["path"]: f["rule"] for f in findings}


class Tickets(shared.Case):
    def adopt(self, files=OLD, **policy):
        repo(self.root / "shop", {"page": "old\n", **files})
        return self.c.call("project.adopt", dict(
            id="shop", repos={"web": str(self.root / "shop")}, policy=dict(policy or dict(static_only=True))))

    def deliver(self, *edits, scope="web/**"):
        page = diff("page", "old\n", "new\n")
        self.c.call("ticket.submit", dict(
            id="shop-1", project="shop", title="Change it", authorized=True, scope=[scope], acceptance=["page"],
            verification=dict(page=dict(path="web/page", equals="new\n")), edits=[dict(web=page + edit) for edit in edits]))
        return self.go_on()

    def go_on(self):
        self.c.call("run", dict(ticket="shop-1"))
        t = self.t("shop")
        return t, self.c.need("proof", t["candidate"])

    def test_what_was_there_before_does_not_stop_a_ticket(self):
        self.adopt()
        t, proof = self.deliver("", scope="web/page")
        self.assertEqual((t["state"], proof["passed"], proof["findings"]), ("completed", True, []))
        # It stays visible, also in the evidence.
        self.assertEqual((rules(proof["inherited"]), proof["inherited_count"]), (RULES, 5))
        self.assertIn(rules(proof["inherited"]), [rules(e["inherited"]) for e in (json.loads(x) for x in map(
            self.c.read, proof["evidence"]) if x.startswith(b"{")) if "inherited" in e])

    def test_what_the_ticket_adds_stops_it(self):
        self.adopt()
        wrong, right = (OLD["count.py"] + "size: int = " + value for value in ("'big'\n", "3\n"))
        t, proof = self.deliver(diff("count.py", OLD["count.py"], wrong), diff("count.py", OLD["count.py"], right))
        self.assertEqual((t["state"], proof["reason"]), ("repair", "static_failure"))
        self.assertEqual([(f["path"], f["line"]) for f in proof["findings"]], [("web/count.py", 2)])
        self.assertEqual(rules(proof["inherited"]), RULES)
        # The agent corrects its own line and leaves the others.
        t, proof = self.go_on()
        self.assertEqual((t["state"], proof["findings"], rules(proof["inherited"])), ("completed", [], RULES))

    def test_the_agent_sees_what_is_its_own(self):
        self.adopt()
        self.c.call("ticket.submit", dict(
            id="shop-1", project="shop", title="Change it", authorized=True, scope=["web/**"], acceptance=["page"],
            verification=dict(page=dict(path="web/page", equals="new\n")), edits=[dict(web=diff("page", "old\n", "new\n"))]))
        self.c.call("run", dict(ticket="shop-1", until="commit"))
        x = self.t("shop")["attempt"]
        folder = shared.Path(self.c.need("workspace", x)["paths"]["web"])
        (folder / "app.js").write_text("let a = 1; \nlet b = 2; \n")
        seen = self.c.call("check.edit", dict(attempt=x))
        self.assertEqual(([(f["path"], f["line"]) for f in seen["findings"]], rules(seen["inherited"]), seen["inherited_count"]),
                         ([("web/app.js", 2)], RULES, 5))
        self.assertEqual(self.c.call("check.edit", dict(attempt=x, stage="push"))["findings"], [])
        # It stays its own once it is committed. What counts is where the ticket began, not its last commit.
        git(folder, "commit", "-qam", "mine")
        for stage in ("edit", "staged", "push"):
            self.assertEqual([(f["path"], f["line"]) for f in self.c.call("check.edit", dict(attempt=x, stage=stage))["findings"]],
                             [("web/app.js", 2)], stage)

    def test_a_project_with_very_many_keeps_its_answers_short(self):
        self.adopt({"app.js": "let a = 1; \n" * 50})
        t, proof = self.deliver("")
        whole = next(e for e in (json.loads(x) for x in map(self.c.read, proof["evidence"]) if x.startswith(b"{")) if "inherited" in e)
        self.assertEqual((t["state"], len(proof["inherited"]), proof["inherited_count"], len(whole["inherited"])), ("completed", 40, 50, 50))

    def test_a_release_without_a_change(self):
        p = self.adopt()
        self.c.call("release.request", dict(
            id="shop-1", project="shop", expected=p["rev"], pins=delivery.heads(p), authorized=True, title="As it is",
            acceptance=["page"], verification=dict(page=dict(path="web/page", equals="old\n"))))
        self.c.call("run", dict(ticket="shop-1"))
        self.assertEqual(self.t("shop")["state"], "completed")

    def test_the_first_measurement_runs_the_checks_and_counts(self):
        command = dict(id="unit", argv=["python3", "-m", "unittest"], cases=["a.A.test_a"])
        p = self.adopt(checks=[command])
        ran = lambda *a: [dict(rule="unit", state="passed", rc=0, missing=[], log="fine")]
        with patch.object(delivery_baseline, "execute", ran):
            report = self.c.call("check.baseline", dict(project="shop"))
            self.assertEqual((report["passed"], report["stops"], report["finding_count"], rules(report["findings"])),
                             (True, 0, 5, RULES))
            self.assertEqual(delivery_baseline.checked(self.c, p, delivery.heads(p), report["id"])["id"], report["id"])
            # A measurement of an older version names no `stops`. There every finding counts.
            before = {k: v for k, v in report.items() if k != "stops"}
            self.c.put("check_baseline", "before", dict(before, id="before"))
            with self.assertRaises(shared.Error) as found:
                delivery_baseline.checked(self.c, p, delivery.heads(p), "before")
            self.assertEqual(found.exception.code, "upstream_baseline")
            (self.root / "shop/.env").write_text("x\n")
            git(self.root / "shop", "add", "-f", ".")
            git(self.root / "shop", "commit", "-qm", "private")
            self.c.call("project.refresh", dict(project="shop", expected=p["rev"]))
            report = self.c.call("check.baseline", dict(project="shop"))
            self.assertEqual((report["passed"], report["stops"], report["tests"]), (False, 1, []))


class Rule(unittest.TestCase):
    def left(self, before, after, **policy):
        """The findings that stop a change from `before` to `after`, as path and line."""
        before, after = ({k: (0o644, v.encode()) for k, v in files.items()} for files in (before, after))
        known, found = (delivery_checks.scan(files, policy)["findings"] for files in (before, after))
        return [(f["path"], f["rule"], f["line"]) for f in delivery_checks.stops(after, found, before, known, policy)]

    def test_a_line_that_moved_is_old_and_a_copy_is_new(self):
        old = {"a.js": "one; \ntwo;\n"}
        for text, left in (("zero;\none; \n", []), ("one; \none; \n", [2]), ("one;\ntwo; \n", [2]), ("one;\ntwo;\n", []),
                           ("  one;  \n", [])):  # Only indented. What it had is still the same.
            with self.subTest(text):
                self.assertEqual(self.left(old, {"a.js": text}), [("a.js", "format", n) for n in left])
        self.assertEqual(self.left(old, {"b.js": old["a.js"], **old}), [("b.js", "format", 1)])

    def test_a_file_nobody_could_read_has_to_be_right_once_it_changes(self):
        for name, rule, text, more in (("a.py", "syntax", "print 'a'\n", "x = 1\n"), ("requirements.txt", "manifest", "a==\n", "b==1\n")):
            with self.subTest(name):
                self.assertEqual(self.left({name: text}, {name: text}), [])
                self.assertEqual(self.left({name: text}, {name: text + more}), [(name, rule, 1)])
                self.assertEqual(self.left({}, {name: text}), [(name, rule, 1)])

    def test_private_material_size_and_named_rules_stop_everything_however_old(self):
        lock = json.dumps(dict(packages={"node_modules/a": dict(version="1", license="X")}))
        for files, policy, rule in (
                ({".env": "x"}, {}, "credentials"), ({"a.txt": "12345"}, dict(max_file_bytes=4), "size"),
                ({"package-lock.json": lock}, dict(advisories=["a@1"]), "dependency"),
                ({"package-lock.json": lock}, dict(banned_licenses=["X"]), "license"),
                ({"package-lock.json": lock}, dict(dependency_pins=dict(a=dict(version="2"))), "dependency_pin"),
                ({"a.py": "import os\n"}, dict(forbidden_imports={"a": ["os"]}), "architecture"),
                # Whether it keeps to what the policy says about dependencies cannot be told.
                ({"package-lock.json": "{}"}, dict(advisories=["a@1"]), "manifest")):
            with self.subTest(rule):
                self.assertEqual(self.left(files, files, **policy), [(*files, rule, 1)])


if __name__ == "__main__":
    unittest.main()
