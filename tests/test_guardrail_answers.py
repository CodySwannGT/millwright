"""Recorded answers about what covers each need. Offline, in process, synthetic projects."""
import json
from pathlib import Path
import random
import sys
import time
import unittest
from unittest.mock import patch

from helper import Factory, ROOT
from test_control import git, repo
import test_assurance
import test_quality_mcp

sys.path.insert(0, str(ROOT / "engine"))
try:
    import core
    import delivery_baseline
    import execution
    import guardrail_answers as answers
    import guardrail_corrections as corrections
    import guardrail_inventory
    import quality_inventory
    from guardrail_questions import AREAS, CONTROLS, LEADS, MOMENTS, QUESTIONS, RISKS, RULES
finally:
    sys.path.pop(0)

DAY = 86400
WORKFLOW = "steps:\n  - run: zap-baseline.py -t https://staging.example.com\n  - run: echo done\n"
OPTIONS = [
    dict(id="agent", title="Have an agent probe a staging copy", tradeoffs="Cheap. Finds common holes only.",
         spending="none"),
    dict(id="vendor", title="Hire a testing firm", tradeoffs="Thorough. Slow to schedule.", spending="required"),
]


class Case(test_assurance.Case):
    def start(self, **policy):
        self.adopt(**policy)

    def view(self):
        return self.c.call("quality.guardrails", dict(project="p"))

    def question(self, name, view=None):
        area = (view or self.view())["areas"][name.partition(".")[0]]
        return next(q for q in area["questions"] if q["id"] == name)

    def head(self):
        return git(self.project()["mirrors"]["src"], "rev-parse", "main")

    def cite(self, line=2, path="scan.yml"):
        return dict(kind="source", repo="src", path=path, line=line, revision=self.head())

    def said(self, **changes):
        return {**dict(kind="statement", **{"from": "client"}, note="A firm tests the site each spring",
                       at=core.now() - DAY, until=core.now() + 300 * DAY), **changes}

    def ran(self, **changes):
        return {**dict(kind="run", ref="https://ci.example.com/runs/7", at=core.now() - DAY,
                       until=core.now() + 30 * DAY, caught="planted"), **changes}

    def answer(self, question="security.attack", state="covered", **extra):
        prior = self.c.get("guardrail_answer", answers.key("p", question), {})
        return self.c.call("guardrail.assess", dict(dict(
            project="p", question=question, state=state, why="Synthetic reason", expected=prior.get("rev", 0)), **extra))

    def choose(self, option, question="security.attack", **extra):
        record = self.c.need("guardrail_answer", answers.key("p", question))
        return self.c.call("guardrail.choose", dict(dict(
            project="p", question=question, option=option, expected=record["rev"]), **extra))

    def steps(self, do, view=None):
        return [q for row in (view or self.view())["next"] if row["do"] == do for q in row["questions"]]

    def rolled_back(self, *args, **extra):
        """Answer with a version that knows no corrections. It writes only the fields it knows."""
        with patch.object(corrections, "carry", lambda prior, data, replaced=None: (data, None)), \
                patch.object(corrections, "recall", lambda c, record: record):
            saved = self.answer(*args, **extra)
        self.assertNotIn("said", saved)

    def forgetful(self, *args, **extra):
        """Answer with 1.40.48. It knows corrections but does not look for one that an older version wrote over."""
        real = corrections.carry

        def carry(*given):
            data, spoken = real(*given)
            return {k: v for k, v in data.items() if k != "recalled"}, spoken

        with patch.object(corrections, "carry", carry), \
                patch.object(corrections, "recall", lambda c, record: record):
            self.answer(*args, **extra)


class Vocabulary(unittest.TestCase):
    def test_every_pointer_names_a_real_question_and_questions_read_as_questions(self):
        self.assertLessEqual(set(LEADS) | set(CONTROLS.values()) | set(RULES.values()), set(QUESTIONS))
        self.assertLessEqual(set().union(*RISKS.values()), set(AREAS))
        for name, item in QUESTIONS.items():
            self.assertTrue(item["ask"].endswith("?"), name)
            self.assertTrue(item["examples"], name)

    def test_unused_code_tools_are_noticed_in_every_language(self):
        def noticed(path, text):
            files = {path: text.encode()}
            found = dict(quality_inventory.inventory(files), revision="x", skipped=[])
            return bool(guardrail_inventory.capture(files, found)["counts"].get("unused"))

        workflow = "jobs:\n  a:\n    steps:\n      - run: {}\n"
        for command in ("npx knip", "vulture src", "uv run vulture src", "python -m vulture src", "periphery scan",
                        "mint run periphery scan", "cargo machete", "cargo +nightly udeps", "deadcode ./...",
                        "go run golang.org/x/tools/cmd/deadcode@latest ./..."):
            self.assertTrue(noticed(".github/workflows/ci.yml", workflow.format(command)), command)
        for command in ("pip install vulture", "cargo install cargo-machete", "echo unused", "go run ./cmd/server"):
            self.assertFalse(noticed(".github/workflows/ci.yml", workflow.format(command)), command)
        self.assertTrue(noticed("Cargo.toml", '[lints.rust]\ndead_code = "deny"\n'))
        # A name alone is not the tool. A server program is called periphery too.
        for command in ("unused=1 make x", "periphery --config server.toml", "periphery", "UNUSED=knip make x", "unused=1"):
            self.assertFalse(noticed(".github/workflows/ci.yml", workflow.format(command)), command)
        for command in ("CI=1 npx --yes knip", "make build && A='b c' D=\"e f\" npx knip", "npx -p typescript@5 -p knip knip", "pnpm --filter web run knip"):
            self.assertTrue(noticed(".github/workflows/ci.yml", workflow.format(command)), command)
        self.assertTrue(noticed("Cargo.toml", '[lints.rust]\nunused = { level = "deny", priority = -1 }\n'))
        self.assertFalse(noticed("Cargo.toml", '[lints.rust]\nunused = { level = "allow", priority = -1 }\n'))
        self.assertFalse(noticed(".oxlintrc.json", '{"rules": {"no-unused-vars": "allow"}}'))
        self.assertFalse(noticed("Cargo.toml", '[lints.rust]\ndead_code = "allow"\n'))

    def test_a_tool_is_found_behind_its_starter_and_a_program_of_the_project_is_none(self):
        def found(path, text):
            files = {path: text.encode()}
            return guardrail_inventory.capture(files, dict(quality_inventory.inventory(files), revision="x", skipped=[]))["tools"]

        def tools(command):
            return {name for names in found("Makefile", "x:\n\t" + command + "\n").values() for name in names}

        for command in ("go run ./cmd/audit", "go run ./services/coverage", "go run -race ./cmd/audit", "go run ../audit -v", "audit=1 deploy", "state=$(eas build:view 1)", "state=$(show audit)",
                        "npm -w audit start", "npm --workspace audit start", "uv run --only-group audit python x.py", "uv run --no-group audit python x.py",
                        "pnpm --dir audit start", "cargo --config audit run", "make -C test $(T)", "go run -tags audit ./cmd/x", "uv pip audit", "python audit.py", "npx playwright install --with-deps", "knip --version"):
            self.assertEqual(tools(command), {"command"}, command)
        # Each of these options takes a value. Whatever it is called, it is no tool.
        for starter, options in (("uv run", "index default-index index-url extra-index-url find-links"), ("cargo", "target target-dir features"),
                                 ("npm", "registry userconfig loglevel"), ("pnpm", "reporter")):
            for option in options.split():
                command = f"{starter} --{option} audit start"
                self.assertEqual(tools(command), {"command"}, command)
        for command in ("pytest", "uv run --frozen pytest", "uv run python -m pytest", "uv run --with httpx --python=3.12 python3 -I -m pytest -q",
                        "poetry run pytest", "FOO=1 uv run --group dev pytest", "python -m pytest", "exec uv run pytest",
                        "X=1;pytest tests", "FOO=bar&&pytest tests", "A='b;c' pytest", "uv run -- pytest", "python3 -I -B -m pytest", "uv run --only-group audit pytest", "uv run --no-dev pytest"):
            self.assertEqual(tools(command), {"pytest"}, command)
        for command in ("mint run peripheryapp/periphery@2.18.0 scan", "periphery --quiet scan", "periphery scan", "cd ios && (x; periphery scan)"):
            self.assertEqual(tools(command), {"periphery"}, command)
        for command in ("pnpm -w lint", "npm run -w web lint", "pnpm --filter=web run lint", "npm exec -- lint", "cargo +nightly lint"):
            self.assertEqual(tools(command), {"lint"}, command)
        self.assertEqual(tools("go run golang.org/x/vuln/cmd/audit@latest ./..."), {"audit"})
        self.assertEqual(tools("go run -mod=mod github.com/x/deadcode ./..."), {"deadcode"})
        # In a list of what a project checks, allow does not switch anything off.
        self.assertIn("dependencies", found("quality.json", '{"dependabot": "allow"}'))

    def test_long_odd_commands_take_no_time(self):
        for text in ("uv run " + "--a " * 1000 + "!", "A=" * 2000, "A=1 " * 1000 + "!", "npx " + "-p x " * 800 + "!", "go run " + "-" * 4000, "make " * 800,
                     "pnpm " + "--filter=app " * 300 + '"$(TASK)"', "uv run " + "--with=a " * 400 + "$(X)", "npm " + "-w=a -p=b " * 400 + "!",
                     "a/" * 2000 + "=", "a" * 4000 + "=", 'A=";' * 1000, "python " + "-I " * 1300 + "!", "exec " * 800, ";" * 4000, "A='" + "x" * 4000):
            began = time.monotonic()
            guardrail_inventory._programs(text)
            self.assertLess(time.monotonic() - began, 1, text[:20])

    def test_many_rules_in_one_manifest_take_no_time(self):
        rules = [f'rule_{i} = "deny"' for i in range(6000)]
        for text in ("[lints.rust]\n" + "\n".join(rules) + '\nunused = { level = "allow" }\n', "[lints]\nrust = { " + ", ".join(rules) + " }\n"):
            files = {"Cargo.toml": text.encode()}
            report = dict(quality_inventory.inventory(files), revision="x", skipped=[])
            began = time.monotonic()
            found = guardrail_inventory.capture(files, report)
            self.assertLess(time.monotonic() - began, 1.5)
            self.assertNotIn("unused", found["sources"])

    def test_risk_hints_match_the_scanner(self):
        self.assertEqual(set(RISKS), set(guardrail_inventory._HINTS))


class Answers(Case):
    def test_finding_out_why_and_who_can_get_in_take_any_answer_and_no_tool_passes(self):
        self.start()
        self.commit(**{"ci.yml": WORKFLOW, "Makefile": "watch:\n\tprometheus --config x\ndead:\n\tvulture src\n"})
        self.c.call("ontology.index", dict(project="p"))
        for name in ("running.cause", "security.entry", "code.unused"):
            self.assertEqual((self.question(name)["state"], self.question(name)["next"]), ("unknown", "look"))
        self.assertEqual(self.question("running.cause")["leads"], [dict(property="monitoring", tools=["prometheus"])])
        self.assertEqual(self.question("code.unused")["leads"], [dict(property="unused", tools=["vulture"])])
        self.assertEqual(self.question("security.entry")["leads"], [])
        for name in ("running.cause", "security.entry"):
            self.answer(name, "covered", evidence=[self.ran()])
            self.assertEqual(self.question(name)["state"], "covered")

    def test_shared_screen_parts_take_any_answer_and_blocking_fixed_colors_is_only_a_start(self):
        self.start()
        asked = self.question("code.parts")
        self.assertEqual((asked["state"], asked["next"], asked["leads"]), ("unknown", "look", []))
        row = dict(rule="ui.raw-color", tool="react", control="paired", authority="blocking", repositories=["src"])
        found = answers._factory(self.c, self.project(), [("style", row)])
        self.assertEqual([item["id"] for item in found["code.parts"]], ["react"])
        self.assertNotIn("code.consistent", found)
        for change in (dict(authority="advisory"), dict(control="unknown"), dict(repositories=[])):
            self.assertNotIn("code.parts", answers._factory(self.c, self.project(), [("style", {**row, **change})]))
        self.answer("code.consistent", "covered", evidence=[self.said()], respondent_kind="human")
        person = self.c.get("guardrail_answer", answers.key("p", "code.consistent"))
        shown = self.question("code.consistent")
        with patch.object(answers, "_factory", return_value=found):
            self.assertEqual(self.question("code.parts")["state"], "partial")
            self.assertEqual(self.question("code.consistent"), shown)
        self.assertEqual((shown["state"], shown["revision"]), ("covered", 1))
        self.assertEqual(self.c.get("guardrail_answer", answers.key("p", "code.consistent")), person)
        self.answer("code.parts", "not_needed", why="This project has no screens")
        self.assertEqual(self.question("code.parts")["state"], "not_needed")
        self.answer("code.parts", "covered", expected=1, evidence=[self.ran()])
        self.assertEqual(self.question("code.parts")["state"], "covered")

    def test_an_older_version_without_a_question_still_shows_the_report_and_the_answer(self):
        self.start()
        self.answer("code.parts", "covered", evidence=[self.ran()])
        self.c.call("guardrail.correct", dict(project="p", question="security.entry", state="covered",
                                              said="We review access every month", expected=0))
        text = {name: QUESTIONS[name]["ask"] for name in ("code.parts", "security.entry")}
        with patch.dict(QUESTIONS):
            for name in text:
                del QUESTIONS[name]
            for name, ask in text.items():
                self.assertEqual((self.question(name)["state"], self.question(name)["ask"]), ("covered", ask))
            self.answer("code.parts", "missing")
        self.assertEqual((self.question("code.parts")["state"], self.question("code.parts")["ask"]),
                         ("missing", text["code.parts"]))
        self.assertEqual(self.question("security.entry")["state"], "covered")

    def taken(self, name, area, hidden, **extra):
        """A person answered the project's own question before a later version gave its name to a starting one."""
        self.start()
        mine, said = "Are optional modules separated?", "Each module ships alone"
        row = dict(rule="ui.raw-color", tool="react", control="paired", authority="blocking", repositories=["src"])
        colors = answers._factory(self.c, self.project(), [("style", row)])
        with patch.dict(QUESTIONS):
            del QUESTIONS[name]
            self.answer(name, "missing", ask=mine, **extra)
            self.c.call("guardrail.correct", dict(project="p", question=name, state="covered", expected=1, said=said,
                                                  look_for=["modkit"]))
        with patch.object(answers, "_factory", return_value=colors):
            for again in (False, True):
                if again:  # An agent looks again without knowing about any of this.
                    self.answer(name, "covered", evidence=[self.ran()])
                found = self.question(name)
                self.assertEqual((found["ask"], found.get("replaces"), found["state"], found["said"]["note"]),
                                 (mine, extra.get("replaces"), "covered", said))
                self.assertEqual((found["look_for"], found["leads"]), (["modkit"], []))
                self.assertFalse([e for e in found["evidence"] if e["kind"] == "factory"])
                ids = {q["id"] for q in self.view()["areas"][area]["questions"]}
                self.assertEqual(ids & {name, hidden}, {name} if extra else {name, hidden})
        # Another question cannot stand in for it, as if it were the starting one.
        with self.code("invalid_replacement"):
            self.answer(area + ".other", "missing", ask="Do all apps share parts?", replaces=name)

    def test_a_question_somebody_added_under_a_name_that_is_now_built_in_keeps_its_answer(self):
        # Kept from 1.40.49 under its released name. Since #280 the question also stays the project's own
        # after a later answer, instead of turning into the built-in one.
        self.start()
        with patch.dict(QUESTIONS):
            del QUESTIONS["running.cause"]
            self.answer("running.cause", "covered", ask="Can we tell what went wrong?", evidence=[self.ran()])
        self.assertEqual((self.question("running.cause")["state"], self.question("running.cause")["ask"]),
                         ("covered", "Can we tell what went wrong?"))
        self.answer("running.cause", "missing", expected=1)
        self.assertEqual((self.question("running.cause")["state"], self.question("running.cause")["ask"]),
                         ("missing", "Can we tell what went wrong?"))

    def test_a_projects_own_question_stays_that_question_when_its_name_becomes_a_built_in_one(self):
        self.taken("code.parts", "code", "code.unused")

    def test_a_projects_own_question_about_its_credentials_stays_its_own(self):
        self.taken("secrets.cared-for", "secrets", "secrets.history")

    def test_a_projects_own_question_about_its_credentials_keeps_what_it_replaces(self):
        self.taken("secrets.cared-for", "secrets", "secrets.history", replaces="secrets.history")

    def test_a_projects_own_question_keeps_what_it_replaces_when_its_name_becomes_a_built_in_one(self):
        self.taken("code.parts", "code", "code.unused", replaces="code.unused")

    def test_an_older_answer_without_text_or_mark_is_about_the_starting_question(self):
        self.start()
        for name in ("running.cause", "security.entry"):
            self.answer(name, "missing")
            self.c.call("guardrail.correct", dict(project="p", question=name, state="covered", said="We do", expected=1,
                                                  look_for=["modkit"]))
            record = self.c.get("guardrail_answer", answers.key("p", name))
            # 1.40.49 and older wrote neither.
            self.c.put("guardrail_answer", record["id"],
                       {k: v for k, v in record.items() if k not in ("ask", "starting")}, record["rev"])
            self.assertTrue(corrections.starting(name, self.c.get("guardrail_answer", record["id"])))
            before = self.question(name)
            self.assertEqual((before["ask"], before["state"], before["look_for"]),
                             (QUESTIONS[name]["ask"], "covered", ["modkit"]))
            with self.code("fixed_question"):
                self.answer(name, "missing", ask="Something else?")
            self.answer(name, "covered", evidence=[self.ran()])
            after = self.question(name)
            self.assertEqual((after["ask"], after["state"], after["said"]["note"]), (before["ask"], "covered", "We do"))
            # A later version may word the question better. Answers it already has still belong to it.
            with patch.dict(QUESTIONS, {name: dict(QUESTIONS[name], ask="Is it better worded?")}):
                self.answer(name, "covered", evidence=[self.ran()])
                self.assertEqual(self.question(name)["ask"], "Is it better worded?")

    def test_a_projects_own_question_named_running_cause_stays_that_question(self):
        self.taken("running.cause", "running", "running.alarms")

    def test_a_projects_own_question_named_security_entry_stays_that_question(self):
        self.taken("security.entry", "security", "security.attack", replaces="security.attack")

    def test_an_unexamined_project_gets_questions_and_no_verdicts(self):
        self.start()
        view = self.view()
        self.assertEqual(set(view["areas"]), set(AREAS))
        self.assertEqual(self.question("security.attack", view)["state"], "unknown")
        self.assertNotIn("missing", json.dumps([a["counts"] for a in view["areas"].values()]))
        looks = [row for row in view["next"] if row["do"] == "look"]
        self.assertEqual(len(looks), len({row["area"] for row in looks}))
        self.assertIn("behavior.proof", self.steps("look", view))

    def test_a_tool_nobody_listed_can_cover_a_need_and_a_listed_name_cannot(self):
        self.start()
        self.commit(**{"scan.yml": WORKFLOW,
                       "package.json": json.dumps(dict(scripts=dict(secrets="gitleaks detect", load="k6 run x.js")))})
        before = self.view()
        for name in ("load.capacity", "security.attack"):
            self.assertEqual(self.question(name, before)["state"], "unknown")
        self.assertEqual(self.question("load.capacity", before)["leads"], [dict(property="performance", tools=["k6"])])
        self.answer(evidence=[self.cite()])
        after = self.question("security.attack")
        self.assertEqual((after["state"], after["seen_working"], after["evidence"][0]["grade"]),
                         ("covered", False, "declared"))
        self.assertNotIn("zap-baseline", json.dumps(self.c.all("guardrail_answer")))

    def test_the_credit_follows_the_cited_line(self):
        self.start()
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer(evidence=[self.cite()])
        self.commit(**{"scan.yml": "# Moved down by an unrelated edit\n" + WORKFLOW})
        moved = self.question("security.attack")
        self.assertEqual((moved["state"], moved["evidence"][0]["line"], moved["next"]), ("covered", 3, None))
        self.commit(**{"scan.yml": WORKFLOW.replace("  - run: zap", "  # - run: zap")})
        gone = self.question("security.attack")
        self.assertEqual((gone["state"], gone["recorded"], gone["reason"], gone["next"]),
                         ("unknown", "covered", "evidence_gone", "recheck"))
        self.commit(**{"scan.yml": WORKFLOW})
        self.assertEqual(self.question("security.attack")["state"], "covered")
        self.commit(**{"scan.yml": "nothing here\n"})
        self.answer(evidence=[self.said()])
        self.assertEqual(self.question("security.attack")["state"], "covered")

    def test_losing_some_of_the_evidence_leaves_a_partial_answer(self):
        self.start()
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer(evidence=[self.cite(), self.ran()])
        self.assertTrue(self.question("security.attack")["seen_working"])
        self.commit(**{"scan.yml": "nothing here\n"})
        left = self.question("security.attack")
        self.assertEqual((left["state"], left["reason"], left["next"]), ("partial", "evidence_gone", "recheck"))

    def test_an_answer_from_a_person_is_dated_and_expires(self):
        self.start()
        self.answer(evidence=[self.said()], respondent_kind="human")
        held = self.question("security.attack")
        self.assertEqual((held["state"], held["seen_working"], held["evidence"][0]["grade"]), ("covered", False, "stated"))
        later = core.now() + 301 * DAY
        with patch.object(answers, "now", lambda: later):
            old = self.question("security.attack")
        self.assertEqual((old["state"], old["reason"], old["next"]), ("unknown", "evidence_expired", "recheck"))

    def test_a_run_that_caught_nothing_does_not_count_as_seen_working(self):
        self.start()
        self.answer(evidence=[self.ran(caught="nothing")])
        self.assertFalse(self.question("security.attack")["seen_working"])
        self.answer(evidence=[self.ran(caught="real")])
        self.assertTrue(self.question("security.attack")["seen_working"])

    def test_evidence_must_hold_when_it_is_recorded(self):
        self.start()
        self.commit(**{"scan.yml": WORKFLOW, "secrets.yml": "mode: sample\n", "brace.txt": "}\n", ".env": "MODE=sample\n",
                       "key.txt": "token = AK" + "IA" + "B" * 16 + "\n"})
        cases = [
            ("evidence_required", []),
            ("evidence_missing", [self.cite(line=40)]),
            ("evidence_missing", [self.cite(path="absent.yml")]),
            ("weak_evidence", [self.cite(line=1, path="brace.txt")]),
            ("private_file", [self.cite(line=1, path=".env")]),
            ("private_file", [self.cite(line=1, path="key.txt")]),
            ("private_file", [self.cite(line=1, path="secrets.yml")]),
            ("invalid_evidence", [dict(self.cite(), kind=["source"])]),
            ("invalid_evidence", [dict(self.cite(), repo=["src"])]),
            ("invalid_evidence", [self.cite(path="../outside")]),
            ("stale_source", [dict(self.cite(), revision="0" * 40)]),
            ("evidence_missing", [dict(kind="check", id="never-registered")]),
            ("invalid_evidence_dates", [self.said(until=core.now() - 1)]),
            ("invalid_evidence_dates", [self.said(until=core.now() + 900 * DAY)]),
            ("invalid_evidence_dates", [self.ran(at=core.now() + DAY)]),
            ("invalid_evidence", [self.ran(ref="https://user@ci.example.com/7?key=1")]),
            ("invalid_runs", [dict(self.cite(), runs="push")]),
            ("invalid_runs", [dict(self.cite(), runs=dict(stops=True))]),
            ("invalid_runs", [dict(self.cite(), runs=dict(when=[]))]),
            ("invalid_runs", [dict(self.cite(), runs=dict(when="push"))]),
            ("invalid_runs", [dict(self.cite(), runs=dict(when=[["push"]]))]),
            ("invalid_runs", [dict(self.cite(), runs=dict(when=["push", "push"]))]),
            ("invalid_runs", [dict(self.cite(), runs=dict(when=["push"], stops="yes"))]),
            ("invalid_runs", [dict(self.cite(), runs=dict(when=["push"], every_days=1))]),
            ("invalid_runs", [dict(self.cite(), runs=dict(when=["schedule"], every_days=0))]),
            ("invalid_runs", [dict(self.cite(), runs=dict(when=["schedule"], cron="0 7 * * *"))]),
            ("invalid_evidence", [self.said(note="AK" + "IA" + "C" * 16)]),
            ("duplicate_evidence", [self.cite(), self.cite()]),
        ]
        for code, evidence in cases:
            with self.subTest(code=code, evidence=evidence), self.code(code):
                self.answer(evidence=evidence)
        self.assertEqual(self.c.all("guardrail_answer"), [])

    def test_a_link_is_never_evidence(self):
        self.start()
        (self.src / "scan.yml").symlink_to("text")
        self.commit()
        with self.code("evidence_missing"):
            self.answer(evidence=[self.cite(line=1)])

    def test_a_registered_check_is_declared_until_the_factory_sees_it_catch_something(self):
        self.start()
        self.answer("behavior.pieces", evidence=[dict(kind="check", id="content")])
        found = self.question("behavior.pieces")
        self.assertEqual((found["state"], found["seen_working"]), ("covered", False))
        p = self.project()
        self.c.call("project.policy", dict(project="p", expected=p["rev"], policy=dict(checks=[test_assurance.LOAD])))
        self.assertEqual(self.question("behavior.pieces")["reason"], "evidence_gone")

    def test_questions_can_be_added_split_and_ruled_out(self):
        self.start()
        self.answer("behavior.proof", "not_needed", why="A brochure site has no rule worth proving")
        with self.code("question_text_required"):
            self.answer("behavior.ledger", "missing")
        with self.code("invalid_replacement"):
            self.answer("behavior.ledger", "missing", ask="Do totals always balance?", replaces="code.types")
        with self.code("invalid_replacement"):
            self.answer("behavior.ledger", "missing", ask="Do totals always balance?", replaces=["behavior.proof"])
        with self.code("unknown_area"):
            self.answer("vibes.good", "missing", ask="Is it nice?")
        with self.code("fixed_question"):
            self.answer("behavior.pieces", "missing", ask="Is it nice?")
        self.answer("behavior.ledger", "missing", ask="Do totals always balance?", replaces="behavior.surprises")
        view = self.view()
        ids = [q["id"] for q in view["areas"]["behavior"]["questions"]]
        self.assertIn("behavior.ledger", ids)
        self.assertNotIn("behavior.surprises", ids)
        self.assertEqual(self.question("behavior.proof", view)["next"], None)

    def test_a_later_look_keeps_what_it_does_not_mention(self):
        self.start()
        self.answer("behavior.ledger", "missing", ask="Do totals always balance?", replaces="behavior.surprises",
                    importance="low")
        self.answer("behavior.ledger", "partial", evidence=[self.said()])
        found = self.question("behavior.ledger")
        self.assertEqual((found["importance"], found["replaces"], found["next"]), ("low", "behavior.surprises", None))
        with self.code("question_replaced"):
            self.answer("behavior.surprises", "missing")
        with self.code("question_replaced"):
            self.answer("behavior.other", "missing", ask="Does it cope?", replaces="behavior.surprises")
        self.answer("behavior.ledger", "missing", replaces=None)
        self.assertEqual(self.question("behavior.surprises")["state"], "unknown")

    def test_lost_evidence_reopens_a_need_that_was_ruled_out(self):
        self.start()
        self.answer("load.speed", "not_needed", evidence=[self.said()])
        with patch.object(answers, "now", lambda: core.now() + 301 * DAY):
            found = self.question("load.speed")
        self.assertEqual((found["state"], found["reason"], found["next"]), ("unknown", "evidence_expired", "recheck"))

    def test_removing_one_of_two_identical_lines_needs_another_look(self):
        self.start()
        self.commit(**{"scan.yml": "attack:\n  run: npm run check\nlint:\n  run: npm run check\n"})
        self.answer(evidence=[self.cite()])
        self.commit(**{"scan.yml": "lint:\n  run: npm run check\n"})
        self.assertEqual(self.question("security.attack")["reason"], "evidence_gone")

    def test_the_same_command_in_another_job_is_not_the_cited_one(self):
        self.start()
        attack, lint = "attack:\n  steps:\n    - run: npm run check\n", "lint:\n  steps:\n    - run: npm run check\n"
        self.commit(**{"scan.yml": attack})
        self.answer(evidence=[self.cite(line=3)])
        self.commit(**{"scan.yml": "# A note\n" + lint + "\n" + attack.replace("  ", "    ")})
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["evidence"][0]["line"]), ("covered", 8))
        self.commit(**{"scan.yml": lint})
        self.assertEqual(self.question("security.attack")["reason"], "evidence_gone")

    def test_a_setting_under_another_heading_is_not_the_cited_one(self):
        self.start()
        self.commit(**{"tool.toml": "[tests]\nstrict = true\n"})
        self.answer(evidence=[self.cite(path="tool.toml")])
        self.commit(**{"tool.toml": "[docs]\nstrict = true\n\n[tests]\nstrict = true\n"})
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["evidence"][0]["line"]), ("covered", 5))
        self.commit(**{"tool.toml": "[docs]\nstrict = true\n"})
        self.assertEqual(self.question("security.attack")["reason"], "evidence_gone")

    def test_a_statement_is_not_proof_because_the_factory_has_some_cover(self):
        self.start()
        self.answer("secrets.new", evidence=[self.said()])
        found = self.question("secrets.new")
        self.assertEqual((found["state"], found["seen_working"]), ("covered", False))

    def test_the_factory_says_when_its_own_scan_runs_and_nobody_guesses_about_the_rest(self):
        self.start()
        self.assertEqual(self.question("secrets.new")["when"], ["merge"])
        self.assertEqual(self.question("security.attack")["when"], [])
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer("secrets.new", evidence=[dict(self.cite(), runs=dict(when=["push"], stops=True, skippable=True))])
        found = self.question("secrets.new")
        self.assertEqual((found["state"], found["when"]), ("covered", ["push", "merge"]))

    def test_learning_when_something_runs_is_no_news_against_what_a_person_said(self):
        self.start()
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer(evidence=[self.cite()])
        self.c.call("guardrail.correct", dict(project="p", question="security.attack", state="missing",
                                              said="That site is not ours", expected=1))
        self.answer(evidence=[dict(self.cite(), runs=dict(when=["main"]))], respondent_kind="agent")
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["said"]["standing"]), ("missing", "unconfirmed"))
        self.assertEqual(found["when"], ["main"])

    def test_a_damaged_file_spoils_only_its_own_evidence(self):
        self.start()
        self.commit(**{"scan.yml": WORKFLOW, "other.yml": "steps:\n  - run: another check\n"})
        self.answer(evidence=[self.cite()])
        self.answer("load.speed", evidence=[self.said()])
        self.answer("load.capacity", evidence=[self.cite(path="other.yml")])
        mirror = Path(self.project()["mirrors"]["src"])
        blob = git(mirror, "rev-parse", "main:scan.yml")
        stored = mirror / git(mirror, "rev-parse", "--git-path", f"objects/{blob[:2]}/{blob[2:]}")
        stored.chmod(0o600)
        stored.unlink()
        view = self.view()
        self.assertEqual(self.question("security.attack", view)["reason"], "evidence_unavailable")
        for question in ("load.speed", "load.capacity"):
            self.assertEqual(self.question(question, view)["state"], "covered")

    def test_an_answer_needs_a_current_scan(self):
        self.start()
        with patch.object(guardrail_inventory, "parser", lambda: "other"):
            self.assertEqual(self.view()["next"][0]["do"], "refresh")
            with self.code("index_not_current"):
                self.answer(state="missing")
            # The upgrade path: no fetch and no upstream needed.
            self.c.call("ontology.index", dict(project="p"))
            self.answer(state="missing")
            self.assertEqual(self.steps("refresh"), [])
            self.assertEqual(self.question("security.attack")["reason"], "recorded")

    def test_a_recorded_question_keeps_its_own_importance_in_the_next_steps(self):
        self.start()
        self.answer("load.speed", "unknown", importance="high")
        looks = [r for r in self.view()["next"] if r["do"] == "look" and r["area"] == "load"]
        self.assertEqual([(r["questions"], r["importance"]) for r in looks],
                         [(["load.speed"], "high"), (["load.capacity"], "medium")])

    def test_new_exposure_reopens_what_was_ruled_out(self):
        self.start()
        self.answer("behavior.proof", "not_needed")
        self.answer("load.speed", "not_needed")
        self.c.call("mission.set", dict(project="p", id="checkout", title="Collect payments reliably",
                                        needs=[dict(kind="delivery")]))
        view = self.view()
        self.assertEqual(self.steps("recheck", view), ["behavior.proof"])
        self.assertEqual(self.question("behavior.proof", view)["reason"], "new_risk")
        self.answer("behavior.proof", "not_needed")
        self.assertEqual(self.steps("recheck"), [])

    def test_a_new_kind_of_tool_reopens_a_gap(self):
        self.start()
        self.answer("load.capacity", "missing")
        self.assertEqual(self.steps("offer"), ["load.capacity"])
        self.commit(**{"package.json": json.dumps(dict(scripts=dict(load="k6 run x.js")))})
        found = self.question("load.capacity")
        self.assertEqual((found["state"], found["reason"], found["next"]), ("missing", "new_signal", "recheck"))

    def test_only_an_owner_may_answer(self):
        self.start()
        self.c.role = "worker"
        for op in ("guardrail.assess", "guardrail.choose"):
            with self.code("denied"):
                self.c.call(op, dict(project="p", question="security.attack", state="missing", why="No"))

    def test_a_stale_writer_cannot_replace_a_newer_answer(self):
        self.start()
        self.answer(state="missing")
        with self.code("stale_revision"):
            self.answer(state="not_needed", expected=0)


class PlantedFaults(Case):
    """A synthetic baseline record. The real matching and control reading code decides the result."""

    def setUp(self):
        super().setUp()
        self.start()

    def baseline(self, *outcomes, cases=("right",)):
        p = self.project()
        self.c.put("check_baseline", core.uid(), dict(
            project="p", verifier=self.c.instance, pins=answers._pins(p), policy=core.digest(p["policy"]),
            revision=p["rev"], execution=execution.resolve(self.c, p),
            tests=[dict(rule="content", state="passed", expected=list(cases),
                        case_results={case: "passed" for case in cases}, passed_cases=list(cases),
                        controls=[dict(case=case, outcome=o, hits=1) for case, o in zip(cases, outcomes, strict=True)],
                        log_ref=self.c.blob(b"log"), elapsed=1)]))

    def view(self):
        with patch.object(delivery_baseline, "checked", lambda *a: None):
            return super().view()

    def cited(self, state, **extra):
        self.answer("behavior.pieces", state, evidence=[dict(kind="check", id="content")], **extra)

    def state(self):
        found = self.question("behavior.pieces")
        return found["state"], found["reason"], found["next"], found["seen_working"]

    def test_a_catch_is_seen_working_until_the_source_moves_on(self):
        self.baseline("detected")
        self.cited("covered")
        self.assertEqual(self.state(), ("covered", "recorded", None, True))
        self.commit(other="unrelated")
        self.assertEqual(self.state(), ("covered", "recorded", None, False))

    def test_a_miss_outlives_unrelated_commits_until_a_later_catch(self):
        self.cited("covered")
        self.baseline("survived")
        self.assertEqual(self.state(), ("partial", "missed_fault", "recheck", False))
        self.commit(other="unrelated")
        self.assertEqual(self.state(), ("partial", "missed_fault", "recheck", False))
        self.baseline("detected")
        self.assertEqual(self.state(), ("covered", "recorded", None, True))

    def test_a_person_cannot_talk_away_a_miss(self):
        self.baseline("survived")
        self.cited("partial")
        self.c.call("guardrail.correct", dict(project="p", question="behavior.pieces", state="covered",
                                              said="These tests are fine", expected=1))
        self.assertEqual(self.state()[0], "partial")
        # Leaving the check out of a later answer does not hide what it missed.
        self.answer("behavior.pieces", "missing", options=OPTIONS)
        found = self.question("behavior.pieces")
        self.assertEqual((found["state"], found["said"]["standing"], found["next"]), ("partial", "limited", "choose"))
        self.assertEqual(self.choose("agent", "behavior.pieces")["choice"]["option"], "agent")

    def test_a_miss_is_remembered_whenever_the_check_was_cited(self):
        self.baseline("survived")
        self.cited("partial")
        self.answer("behavior.pieces", "missing")
        self.correct("covered")
        self.assertEqual(self.limit(), ("partial", "limited", ["content"]))
        self.correct("unknown")
        self.correct("covered")
        self.assertEqual(self.limit(), ("partial", "limited", ["content"]))
        # Renaming the check does not repair it. A later catch does.
        renamed = dict(test_assurance.CONTENT, id="content-two")
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"], policy=dict(checks=[renamed])))
        self.assertEqual(self.limit(), ("partial", "limited", ["content"]))
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"],
                                           policy=dict(checks=[test_assurance.CONTENT])))
        self.baseline("detected")
        self.assertEqual(self.limit(), ("covered", "unchecked", None))

    def test_a_miss_is_not_forgotten_when_newer_runs_no_longer_mention_the_check(self):
        self.baseline("survived")
        self.cited("partial")
        self.correct("covered")
        row = self.c.all("check_baseline")[-1]
        for number in range(30):
            data = json.dumps(dict(row, id=f"later-{number}")).replace('"content"', '"content-two"')
            self.c.db.execute("INSERT INTO records VALUES('check_baseline', ?, ?)", (f"later-{number}", data))
        self.assertEqual(self.limit(), ("partial", "limited", ["content"]))
        renamed = dict(test_assurance.CONTENT, id="content-two")
        self.c.call("project.policy", dict(project="p", expected=self.project()["rev"], policy=dict(checks=[renamed])))
        self.assertEqual(self.limit(), ("partial", "limited", ["content"]))

    def test_a_run_that_could_not_tell_does_not_push_a_miss_out_of_sight(self):
        self.baseline("survived")
        self.cited("partial")
        self.correct("covered")
        row = self.c.all("check_baseline")[-1]
        for number in range(30):
            later = json.loads(json.dumps(dict(row, id=f"later-{number}")))
            other = json.loads(json.dumps(dict(later["tests"][0], rule="another")))
            other["controls"][0]["outcome"] = "detected"
            later["tests"][0]["controls"][0]["outcome"] = "inconclusive"
            later["tests"].append(other)
            self.c.db.execute("INSERT INTO records VALUES('check_baseline', ?, ?)", (later["id"], json.dumps(later)))
        self.assertEqual(self.limit(), ("partial", "limited", ["content"]))

    def test_ruling_a_check_out_for_one_question_does_not_rule_it_out_for_the_other(self):
        self.baseline("survived")
        check = [dict(kind="check", id="content")]
        self.cited("partial")
        self.correct("covered")
        self.answer("behavior.parts", "partial", ask="Are the parts tested?", evidence=check)
        self.c.call("guardrail.correct", dict(project="p", question="behavior.parts", state="covered", said="Not that one",
                                              unrelated=["content"], expected=1))
        self.answer("behavior.parts", "missing", replaces="behavior.pieces")
        found = self.question("behavior.parts")
        self.assertEqual((found["state"], found["said"]["limited_by"]), ("partial", ["content"]))

    def test_a_check_that_belongs_to_one_of_two_joined_questions_still_counts(self):
        self.baseline("survived")
        check = [dict(kind="check", id="content")]
        self.cited("partial")
        self.answer("behavior.parts", "partial", ask="Are the parts tested?", evidence=check)
        self.correct("covered", unrelated=["content"])
        self.answer("behavior.parts", "partial", evidence=check, replaces="behavior.pieces")
        found = self.question("behavior.parts")
        self.assertEqual((found["state"], found["said"]["limited_by"]), ("partial", ["content"]))
        self.c.call("guardrail.correct", dict(project="p", question="behavior.parts", state="covered", said="Not that one",
                                              unrelated=["content"], expected=found["revision"]))
        self.assertEqual(self.question("behavior.parts")["state"], "covered")

    def test_a_person_can_say_a_check_was_cited_for_the_wrong_question(self):
        self.baseline("survived")
        self.cited("partial")
        with self.assertRaises(core.Error):
            self.correct("covered", unrelated=["never-cited"])
        self.correct("covered", unrelated=["content"])
        self.assertEqual(self.limit(), ("covered", "unchecked", None))
        self.answer("behavior.pieces", "missing")
        self.assertEqual(self.limit(), ("covered", "unconfirmed", None))

    def test_a_check_ruled_out_for_a_question_stays_ruled_out_through_a_rollback(self):
        self.baseline("survived")
        self.cited("partial")
        self.correct("covered", unrelated=["content"])
        self.rolled_back("behavior.pieces", "missing", respondent_kind="agent")
        with patch("time.time", lambda at=core.now() + 60: at):
            self.forgetful("behavior.pieces", "covered", why="A vendor tests it", respondent_kind="human",
                           evidence=[self.said()])
        self.assertEqual(self.limit()[::2], ("covered", None))
        self.answer("behavior.pieces", "missing", respondent_kind="agent")
        self.assertEqual(self.limit()[::2], ("covered", None))

    def correct(self, state, **extra):
        rev = self.question("behavior.pieces")["revision"]
        return self.c.call("guardrail.correct", dict(dict(project="p", question="behavior.pieces", state=state,
                                                          said="These tests are fine", expected=rev), **extra))

    def limit(self):
        found = self.question("behavior.pieces")
        return found["state"], found["said"]["standing"], found["said"].get("limited_by")

    def cases(self, *names):
        p = self.project()
        self.c.call("project.policy", dict(project="p", expected=p["rev"], policy=dict(
            checks=[dict(test_assurance.CONTENT, cases=list(names))])))

    def test_one_case_passing_cannot_excuse_another(self):
        self.cases("a", "b")
        self.cited("covered")
        self.baseline("detected", "survived", cases=("a", "b"))
        self.assertEqual(self.state()[:3], ("partial", "missed_fault", "recheck"))
        self.baseline("detected", "runtime_error", cases=("a", "b"))
        self.assertEqual(self.state()[:3], ("partial", "missed_fault", "recheck"))
        self.cases("a", "renamed")
        self.assertEqual(self.state()[:3], ("partial", "missed_fault", "recheck"))
        self.cases()
        self.assertEqual(self.state()[:3], ("partial", "missed_fault", "recheck"))
        self.cases("a", "renamed")
        self.baseline("detected", "detected", cases=("a", "renamed"))
        self.assertEqual(self.state(), ("covered", "recorded", None, True))
        # A case that has never run is unproven. It does not bring back a miss that was already fixed.
        self.cases("a", "renamed", "added")
        self.assertEqual(self.state()[:3], ("covered", "recorded", None))

    def test_inconclusive_runs_do_not_push_a_miss_out_of_sight(self):
        self.cited("covered")
        self.baseline("survived")
        for _ in range(30):
            self.baseline("runtime_error")
        self.assertEqual(self.state()[1], "missed_fault")

    def test_a_known_miss_moves_on_to_an_offer(self):
        self.baseline("survived")
        self.cited("partial", options=OPTIONS)
        self.assertEqual(self.state()[:3], ("partial", "recorded", "choose"))
        self.choose("agent", "behavior.pieces")
        self.assertEqual(self.state()[2], "approve")


class ConfiguredRules(Case):
    def test_a_rule_with_nothing_to_inspect_is_not_seen_working(self):
        self.c.call("project.adopt", dict(id="p", repos={"src": str(self.src)},
                                          policy=dict(static_only=True, quality=dict(packs=["python"]))))
        self.answer("security.code", evidence=[dict(kind="check", id="py.sql-value")])
        found = self.question("security.code")
        self.assertEqual((found["seen_working"], found["evidence"][0]["grade"]), (False, "declared"))

    def test_rule_names_with_slashes_can_be_cited(self):
        policy = dict(quality=dict(native=dict(lint=dict(cases={"react-hooks/rules-of-hooks": {}}))))
        self.start()
        found, = answers._evidence(self.c, dict(self.project(), policy=policy), {},
                                   [dict(kind="check", id="react-hooks/rules-of-hooks")])
        self.assertFalse(found["missed"])


class FactoryCredit(Case):
    def test_the_credential_scan_counts_without_setup_but_never_as_full_cover(self):
        self.start()
        found = self.question("secrets.new")
        self.assertEqual((found["state"], found["reason"], found["seen_working"]), ("partial", "factory_only", True))
        self.assertEqual(found["evidence"][0]["id"], "credential_scan")
        self.assertEqual(self.question("secrets.history")["state"], "unknown")

    def test_a_scan_that_misses_its_planted_problem_gets_no_credit(self):
        self.start()
        with patch.object(answers.delivery_checks, "scan", lambda files, policy: dict(findings=[])):
            self.assertEqual(self.question("secrets.new")["state"], "unknown")

    def test_only_the_current_reviewer_and_a_recent_finding_prove_the_review(self):
        self.start()
        import code_review
        def proof(provider="codex", age=0):
            row = self.c.put("code_review", core.uid(), dict(project="p", data=dict(
                verdict="changes_requested", provider=provider)))
            with patch.object(code_review, "policy", lambda policy: True), \
                    patch.object(code_review, "binding", lambda c, p: dict(environment="codex")), \
                    patch.object(answers, "now", lambda: core.now() + age):
                found = self.question("review.independent")["seen_working"]
            self.c.db.execute("delete from records where kind='code_review' and id=?", (row["id"],))
            return found
        self.assertTrue(proof())
        self.assertFalse(proof(provider="earlier"))
        self.assertFalse(proof(age=answers.YEAR + DAY))

    def test_a_ruled_out_need_stays_ruled_out(self):
        self.start()
        self.answer("secrets.new", "not_needed")
        self.assertEqual(self.question("secrets.new")["state"], "not_needed")


class Offers(Case):
    def setUp(self):
        super().setUp()
        self.start()

    def tickets(self):
        return self.c.all("ticket")

    def test_a_pick_opens_one_unapproved_ticket_and_changes_nothing_else(self):
        policy, status = self.project()["policy"], self.c.call("mission.status", dict(project="p"))
        self.answer(state="missing", importance="high", options=OPTIONS)
        self.assertEqual(self.steps("choose"), ["security.attack"])
        revision = self.c.need("guardrail_answer", answers.key("p", "security.attack"))["rev"]
        picked = self.choose("vendor", respondent_kind="human")
        ticket, = self.tickets()
        self.assertIs(ticket["authorized"], False)
        self.assertEqual(ticket["id"], picked["choice"]["ticket"])
        self.assertIn("needs spending", ticket["instructions"])
        with self.code("stale_revision"):
            self.choose("vendor", expected=revision)
        with self.code("choice_in_progress"):
            self.choose("agent")
        self.assertEqual(len(self.tickets()), 1)
        self.assertEqual(self.steps("approve"), ["security.attack"])
        self.c.put("ticket", ticket["id"], dict(ticket, authorized=True))
        self.assertEqual((self.steps("approve"), self.steps("wait")), ([], ["security.attack"]))
        self.assertEqual(self.project()["policy"], policy)
        self.assertEqual(self.c.call("mission.status", dict(project="p")), status)

    def test_declining_is_quiet_and_survives_another_look(self):
        self.answer(state="missing", options=OPTIONS)
        self.choose("none", why="Not this year")
        self.answer(state="missing")
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["next"], found["choice"]["option"]), ("missing", None, "none"))
        self.assertEqual(self.tickets(), [])

    def test_finished_work_asks_for_another_look_and_cancelled_work_offers_again(self):
        self.answer(state="missing", options=OPTIONS)
        self.choose("agent")
        ticket, = self.tickets()
        self.c.put("ticket", ticket["id"], dict(ticket, state="completed"))
        done = self.question("security.attack")
        self.assertEqual((done["state"], done["next"], done["reason"]), ("missing", "recheck", "work_finished"))
        self.answer(state="missing")
        self.assertEqual(self.steps("choose"), ["security.attack"])
        self.choose("agent")
        second = next(t for t in self.tickets() if t["id"] != ticket["id"])
        self.c.put("ticket", second["id"], dict(second, state="cancelled"))
        self.assertEqual(self.steps("choose"), ["security.attack"])

    def test_looking_again_never_starts_the_same_work_twice(self):
        self.answer(state="missing", options=OPTIONS)
        self.choose("agent")
        reworded = [dict(OPTIONS[0], tradeoffs="Cheap and quick."), OPTIONS[1]]
        for state, extra in (("missing", dict(options=reworded)), ("unknown", {}), ("missing", dict(options=reworded))):
            self.answer(state=state, **extra)
        with self.code("choice_in_progress"):
            self.choose("agent")
        self.answer("security.staging", "missing", ask="Is staging probed?", replaces="security.attack", options=OPTIONS)
        self.assertEqual(self.steps("approve"), ["security.staging"])
        for question in ("security.staging", "security.attack"):
            with self.assertRaises(core.Error):
                self.choose("agent", question)
        self.assertEqual(len(self.tickets()), 1)

    def test_a_decline_lasts_until_the_need_is_covered(self):
        self.answer(state="missing", options=OPTIONS)
        self.choose("none")
        self.answer(state="unknown")
        self.answer(state="missing", options=OPTIONS)
        self.assertEqual(self.question("security.attack")["next"], None)
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer(evidence=[self.cite()])
        self.answer(state="missing", options=OPTIONS)
        self.assertEqual(self.question("security.attack")["next"], "choose")

    def test_a_decline_is_asked_again_when_the_project_takes_on_a_new_risk(self):
        self.answer("shipping.undo", "missing", options=OPTIONS)
        self.choose("none", "shipping.undo")
        self.assertEqual(self.question("shipping.undo")["next"], None)
        self.c.call("mission.set", dict(project="p", id="checkout", title="Collect payments reliably",
                                        needs=[dict(kind="delivery")]))
        found = self.question("shipping.undo")
        self.assertEqual((found["reason"], found["next"]), ("new_risk", "recheck"))
        self.answer("shipping.undo", "missing", options=OPTIONS)
        self.assertEqual(self.question("shipping.undo")["next"], "choose")
        self.choose("none", "shipping.undo")
        self.assertEqual(self.question("shipping.undo")["next"], None)

    def test_an_open_ticket_still_needs_an_answer_after_the_gap_changes(self):
        for state, extra in (("covered", dict(evidence=[self.said()])), ("not_needed", {}), ("unknown", {})):
            question = "security." + state.replace("_", "-")
            self.answer(question, "missing", ask="Is this covered?", options=OPTIONS)
            self.choose("agent", question)
            self.answer(question, state, **extra)
            self.assertIn(question, self.steps("approve"), state)
        self.assertIn("security.unknown", self.steps("look"))

    def test_a_question_that_comes_back_takes_its_ticket_with_it(self):
        self.answer(state="missing", options=OPTIONS)
        self.choose("agent")
        self.answer("security.staging", "missing", ask="Is staging probed?", replaces="security.attack")
        self.assertEqual(self.steps("approve"), ["security.staging"])
        self.answer("security.staging", "missing", replaces=None)
        self.assertEqual(self.steps("approve"), ["security.attack"])

    def test_work_replaced_elsewhere_can_be_picked_again(self):
        self.answer(state="missing", options=OPTIONS)
        self.choose("agent")
        ticket, = self.tickets()
        self.c.put("ticket", ticket["id"], dict(ticket, state="superseded"))
        self.assertEqual(self.steps("choose"), ["security.attack"])

    def test_a_pick_for_a_small_gap_still_asks_for_approval(self):
        self.answer(state="missing", importance="low", options=OPTIONS)
        self.choose("agent")
        self.assertEqual(self.steps("approve"), ["security.attack"])

    def test_a_small_gap_is_counted_without_asking_for_work(self):
        self.answer(state="missing", importance="low")
        view = self.view()
        self.assertEqual(view["areas"]["security"]["counts"]["missing"], 1)
        self.assertEqual(self.question("security.attack", view)["next"], None)

    def test_a_question_for_the_client_waits_for_a_person(self):
        self.answer(state="unknown", ask_client="Does anyone test the live site for ways in?")
        row, = [r for r in self.view()["next"] if r["do"] == "ask"]
        self.assertEqual((row["questions"], row["owner"]), (["security.attack"], "human"))

    def test_options_need_a_gap_and_a_known_pick(self):
        with self.code("options_need_a_gap"):
            self.answer(state="unknown", options=OPTIONS)
        with self.code("invalid_options"):
            self.answer(state="missing", options=[dict(OPTIONS[0], id="none")])
        self.answer(state="missing", options=OPTIONS)
        with self.code("unknown_option"):
            self.choose("other")
        self.assertEqual(self.tickets(), [])


class Corrections(Case):
    """An agent examines. A person only says what it got wrong, and that lasts."""
    WORD = "We page the person on call. You missed it."

    def setUp(self):
        super().setUp()
        self.start()

    def correct(self, state="covered", question="security.attack", project="p", **extra):
        prior = self.c.get("guardrail_answer", answers.key(project, question), {})
        return self.c.call("guardrail.correct", dict(dict(
            project=project, question=question, state=state, said=self.WORD, expected=prior.get("rev", 0)), **extra))

    def shown(self, question="security.attack"):
        found = self.question(question)
        return found["state"], found["reason"], found["next"], found.get("said", {}).get("standing")

    def test_a_later_look_that_finds_nothing_keeps_what_a_person_said(self):
        for speak in (lambda: self.correct(), lambda: self.answer(evidence=[self.said()]),
                      lambda: (self.commit(**{"scan.yml": WORKFLOW}),
                               self.answer(evidence=[self.cite()], respondent_kind="human"))):
            with self.subTest():
                self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
                speak()
                for _ in range(2):
                    self.answer(state="missing", why="Found nothing in the repository", respondent_kind="agent")
                    self.assertEqual(self.shown(), ("covered", "person_said", None, "unconfirmed"))
                found = self.question("security.attack")
                self.assertEqual((found["recorded"], found["seen_working"]), ("missing", False))

    def test_a_correction_sends_an_agent_to_look_and_proof_takes_over(self):
        self.answer(state="missing")
        self.correct(look_for=["pagerly"])
        self.assertEqual(self.shown(), ("covered", "person_said", "look", "unchecked"))
        self.assertEqual(self.question("security.attack")["look_for"], ["pagerly"])
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer(evidence=[self.cite()])
        self.assertEqual(self.shown(), ("covered", "recorded", None, "agrees"))
        # Losing that proof returns to what the person said, and an agent still has to look again.
        self.commit(**{"scan.yml": "nothing here\n"})
        self.assertEqual(self.shown(), ("covered", "person_said", "recheck", "unconfirmed"))

    def test_new_evidence_that_disagrees_is_shown_beside_it_and_the_person_decides(self):
        self.correct()
        self.commit(**{"scan.yml": "steps:\n  - run: paging is switched off\n"})
        self.answer(state="missing", evidence=[self.cite()], why="The workflow switches it off")
        self.assertEqual(self.shown(), ("unknown", "person_disagreement", "ask", "disagreement"))
        found = self.question("security.attack")
        self.assertEqual((found["recorded"], found["why"], found["said"]["state"], found["said"]["note"]),
                         ("missing", "The workflow switches it off", "covered", self.WORD))
        self.assertEqual([row["owner"] for row in self.view()["next"] if row["do"] == "ask"], ["human"])
        # Once the person has seen that evidence and says so again, the same evidence is not news.
        self.correct()
        self.answer(state="missing", evidence=[self.cite()])
        self.assertEqual(self.shown(), ("covered", "person_said", None, "unconfirmed"))

    def test_a_person_can_say_that_something_found_does_not_count(self):
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer(evidence=[self.cite()])
        self.correct("missing")
        self.assertEqual(self.shown()[0], "missing")
        self.answer(evidence=[self.cite()])
        self.assertEqual(self.shown()[::3], ("missing", "unconfirmed"))
        self.answer(state="missing", options=OPTIONS)
        self.assertEqual(self.shown(), ("missing", "recorded", "choose", "agrees"))

    def test_what_a_person_said_expires_and_only_a_person_renews_it(self):
        self.answer(state="missing")
        self.correct(until=core.now() + DAY)
        with patch("guardrail_corrections.now", return_value=core.now() + 2 * DAY):
            self.answer(state="missing")
            self.assertEqual(self.shown(), ("missing", "person_expired", "ask", "expired"))
        self.correct()
        self.assertEqual(self.shown()[0], "covered")

    def test_a_need_a_person_ruled_out_is_asked_again_when_a_new_risk_appears(self):
        self.correct("not_needed", "behavior.proof")
        self.answer("behavior.proof", "missing")
        self.assertEqual(self.shown("behavior.proof")[0], "not_needed")
        self.c.call("mission.set", dict(project="p", id="checkout", title="Collect payments reliably",
                                        needs=[dict(kind="delivery")]))
        self.assertEqual(self.shown("behavior.proof")[1:3], ("person_new_risk", "ask"))

    def test_what_the_factory_does_itself_still_counts(self):
        self.correct("missing", "secrets.new")
        self.assertEqual(self.shown("secrets.new")[0], "partial")
        self.correct("covered", "secrets.new")
        found = self.question("secrets.new")
        self.assertEqual((found["state"], found["seen_working"]), ("covered", False))

    def test_a_gap_a_person_says_is_covered_starts_no_work(self):
        self.answer(state="missing", options=OPTIONS)
        self.correct()
        with self.code("no_open_gap"):
            self.choose("agent")

    def test_a_name_reaches_another_project_only_when_it_may_be_shared(self):
        self.c.call("project.adopt", dict(id="q", repos={"src": str(self.src)}, policy={}))
        self.correct(project="q", look_for=["acme pager"])
        self.assertNotIn("look_for", self.question("security.attack"))
        self.correct(project="q", look_for=["pagerly"], shared=True)
        self.correct(project="q", look_for=["acme siren"])
        self.assertEqual(self.question("security.attack")["look_for"], ["pagerly"])
        self.assertNotIn("said", self.question("security.attack"))
        self.assertEqual(self.c.call("quality.guardrails", dict(project="q"))["areas"]["security"]["questions"][2]["look_for"],
                         ["acme pager", "acme siren", "pagerly"])
        # Sending a name again without the mark takes it back.
        self.correct(project="q", look_for=["pagerly"])
        self.assertNotIn("look_for", self.question("security.attack"))

    def test_citing_an_old_statement_does_not_undo_a_correction(self):
        old = self.said(note="We have no monitoring", at=core.now() - 90 * DAY)
        self.answer(state="missing", evidence=[old])
        self.correct()
        self.answer(state="missing", evidence=[old])
        self.assertEqual(self.shown()[::3], ("covered", "unconfirmed"))
        self.assertEqual(self.question("security.attack")["said"]["note"], self.WORD)
        self.answer(state="partial", evidence=[self.said(note="Only at weekends now", at=core.now() + 20)])
        self.assertEqual(self.question("security.attack")["said"]["note"], "Only at weekends now")

    def test_a_statement_keeps_the_answer_it_was_given_for(self):
        said = self.said()
        self.answer(evidence=[said])
        self.commit(**{"scan.yml": "steps:\n  - run: scanning is switched off\n"})
        self.answer(state="missing", evidence=[said, self.cite()])
        self.assertEqual((self.shown()[::3], self.question("security.attack")["said"]["state"]),
                         (("unknown", "disagreement"), "covered"))

    def test_a_replacement_question_keeps_what_a_person_said(self):
        self.correct()
        self.answer("security.pentest", "missing", ask="Has anyone attacked the site?", replaces="security.attack")
        found = self.question("security.pentest")
        self.assertEqual((found["state"], found["said"]["note"]), ("covered", self.WORD))

    def test_the_latest_words_speak_whatever_order_they_are_cited_in(self):
        old = self.said(at=core.now() - 90 * DAY)
        new = self.said(note="We stopped paying them")
        for evidence in ([old, new], [new, old]):
            self.answer(evidence=[old])
            self.answer(state="missing", evidence=evidence)
            found = self.question("security.attack")
            self.assertEqual((found["state"], found["said"]["note"], found["said"]["standing"]),
                             ("missing", "We stopped paying them", "agrees"))

    def test_a_direct_answer_is_shown_in_its_own_words_and_beats_older_ones(self):
        old = self.said(at=core.now() - 90 * DAY)
        self.answer(evidence=[old])
        self.answer(state="missing", why="We dropped that firm", evidence=[old], respondent_kind="human")
        self.assertEqual(self.question("security.attack")["said"]["note"], "We dropped that firm")
        self.answer(evidence=[self.said(note="The firm came in October", at=core.now() - 30 * DAY)])
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["said"]["note"]), ("missing", "We dropped that firm"))

    def test_two_answers_become_one_when_a_question_replaces_another(self):
        self.answer("security.pentest", "missing", ask="Has anyone attacked the site?")
        self.correct("missing", "security.pentest", said="No outside test yet")
        with patch("guardrail_corrections.now", return_value=core.now() + 60):
            self.correct(said="Our scanner runs nightly")
        self.answer("security.pentest", "missing", replaces="security.attack")
        said = self.question("security.pentest")["said"]
        self.assertEqual((said["state"], said["note"], said["before"]["note"]),
                         ("covered", "Our scanner runs nightly", "No outside test yet"))

    def test_a_question_that_comes_back_keeps_the_latest_answer(self):
        self.correct()
        self.answer("security.pentest", "missing", ask="Has anyone attacked the site?", replaces="security.attack")
        with patch("guardrail_corrections.now", return_value=core.now() + 60):
            self.correct("missing", "security.pentest", said="We stopped that")
        self.answer("security.pentest", "missing", replaces=None)
        said = self.question("security.attack")["said"]
        self.assertEqual((said["state"], said["note"]), ("missing", "We stopped that"))

    def test_a_shared_name_can_be_taken_back_after_its_question_was_replaced(self):
        self.c.call("project.adopt", dict(id="q", repos={"src": str(self.src)}, policy={}))
        self.c.call("ontology.index", dict(project="q"))
        self.correct(project="q", look_for=["pagerly"], shared=True)
        self.c.call("guardrail.assess", dict(project="q", question="security.pentest", state="missing", why="Looked",
                                             ask="Has anyone attacked the site?", replaces="security.attack"))
        self.assertEqual(self.question("security.attack")["look_for"], ["pagerly"])
        self.correct("covered", "security.pentest", "q", look_for=["pagerly"])
        self.assertNotIn("look_for", self.question("security.attack"))

    def test_a_direct_answer_can_be_taken_back(self):
        self.answer(state="not_needed", respondent_kind="human")
        self.correct("unknown", said="I was wrong about that")
        self.assertEqual(self.shown(), ("unknown", "recorded", "look", None))
        # Citing what they had said before does not bring it back.
        self.answer(evidence=[self.said(at=core.now() - 90 * DAY)])
        self.assertNotIn("said", self.question("security.attack"))

    def test_no_order_of_looks_and_answers_loses_the_latest_words(self):
        clock = [core.now() + 1000]
        with patch("time.time", lambda: clock[0]):
            self.c.call("ontology.index", dict(project="p"))
            for seed in range(12):
                pick, last, heard = random.Random(seed), None, []
                self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
                for step in range(7):
                    clock[0] += 1000
                    do = pick.choice(["correct", "statement", "old", "both", "human", "look", "cites"])
                    state, words = pick.choice(["covered", "partial", "missing"]), f"words {step}"
                    own = self.ran(ref=f"https://ci.example.com/{step}")
                    if do == "correct":
                        self.correct(state, said=words)
                        last = state, words, clock[0]
                    elif do == "human":
                        self.answer(state=state, why=words, evidence=[*heard[-1:], own], respondent_kind="human")
                        last = state, words, clock[0]
                    elif do == "look" or not heard and do == "cites":
                        self.answer(state=pick.choice([state, "unknown"]), evidence=[own])
                    elif do == "cites":
                        self.answer(state=state, evidence=[own, pick.choice(heard)])
                    else:
                        said = self.said(note=words, at=clock[0] - (10 ** 6 if do == "old" else 5))
                        spoken = [said, *heard[-1:]] if do == "both" else [said]
                        self.answer(state=state, evidence=pick.sample(spoken, len(spoken)))
                        heard.append(said)
                        if not last or said["at"] > last[2]:
                            last = state, words, said["at"]
                    said = self.question("security.attack").get("said")
                    self.assertEqual(said and (said["state"], said["note"], said["at"]), last, (seed, step, do))

    def test_no_order_of_replacements_moves_or_revives_an_answer(self):
        starters, clock = ("security.attack", "security.code"), [core.now() + 1000]
        with patch("time.time", lambda: clock[0]):
            self.c.call("ontology.index", dict(project="p"))
            for seed in range(12):
                pick, stands, words = random.Random(seed), None, {}
                self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
                self.answer("security.pentest", "missing", ask="Has anyone attacked the site?")
                for step in range(9):
                    clock[0] += 1000
                    asked = [q for q in (*starters, "security.pentest") if q != stands]
                    do, name = pick.choice(["say", "say", "direct", "back", "stand", "look"]), pick.choice(asked)
                    both = [name] + ([stands] if name == "security.pentest" and stands in words else [])
                    if do == "stand":
                        stands = pick.choice([None, *starters])
                        self.answer("security.pentest", "missing", replaces=stands)
                    elif do == "look":
                        self.answer(name, "unknown")
                    elif do == "say":
                        self.correct("covered", name, said=f"words {step}")
                        words.update({q: (clock[0], f"words {step}") for q in both})
                    elif do == "direct":
                        self.answer(name, "missing", why=f"words {step}", respondent_kind="human")
                        words.update({q: (clock[0], f"words {step}") for q in both})
                    elif any(q in words for q in both):
                        self.correct("unknown", name, said="Never mind")
                        for q in both:
                            words.pop(q, None)
                    view = self.view()
                    for name in (q for q in (*starters, "security.pentest") if q != stands):
                        about = [name] + ([stands] if name == "security.pentest" and stands else [])
                        want = max((words[q] for q in about if q in words), default=(0, None))[1]
                        got = self.question(name, view).get("said", {}).get("note")
                        self.assertEqual(got, want, (seed, step, do, name, stands))

    def test_a_statement_behind_an_open_question_still_gives_the_answer_later(self):
        said = self.said()
        self.answer(state="unknown", evidence=[said], ask_client="Does that cover the new site?")
        self.assertNotIn("said", self.question("security.attack"))
        self.answer(evidence=[said])
        self.answer(state="missing")
        self.assertEqual(self.shown()[::3], ("covered", "unconfirmed"))

    def test_a_new_risk_stays_until_a_person_answers_it(self):
        with patch("guardrail_inventory.parser", lambda: "other"):
            self.correct("not_needed", "behavior.proof")
        self.c.call("ontology.index", dict(project="p"))
        self.answer("behavior.proof", "missing")
        self.assertEqual(self.shown("behavior.proof")[0], "not_needed")
        self.c.call("mission.set", dict(project="p", id="checkout", title="Collect payments reliably",
                                        needs=[dict(kind="delivery")]))
        self.assertEqual(self.shown("behavior.proof")[1:3], ("person_new_risk", "ask"))
        # Another look is not an answer from the person.
        self.answer("behavior.proof", "missing")
        self.assertEqual(self.shown("behavior.proof")[1:3], ("person_new_risk", "ask"))
        # Neither is asking about the same need in other words.
        self.answer("behavior.ledger", "missing", ask="Do totals always balance?", replaces="behavior.proof")
        self.assertEqual(self.shown("behavior.ledger")[1:3], ("person_new_risk", "ask"))
        self.correct("not_needed", "behavior.ledger")
        self.assertEqual(self.shown("behavior.ledger")[0], "not_needed")

    def test_old_words_with_a_new_date_are_not_a_new_answer(self):
        self.answer(evidence=[self.said(at=core.now() - 90 * DAY)])
        self.answer(state="missing", evidence=[self.said()])
        found = self.question("security.attack")
        self.assertEqual((found["said"]["state"], found["said"]["at"] < core.now() - 80 * DAY), ("covered", True))
        # Saying the same thing again renews it.
        self.answer(evidence=[self.said()])
        self.assertGreater(self.question("security.attack")["said"]["at"], core.now() - 2 * DAY)

    def test_a_correction_comes_back_when_a_version_in_between_forgot_it(self):
        self.rolled_back(state="missing", respondent_kind="agent")
        self.correct()
        self.rolled_back(state="missing", respondent_kind="agent")
        self.forgetful(state="missing", why="Looked again", respondent_kind="agent")
        self.assertIsNone(self.c.need("guardrail_answer", answers.key("p", "security.attack"))["said"])
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["said"]["note"], found["why"], found["revision"]),
                         ("covered", self.WORD, "Looked again", 4))
        # The next answer keeps it, and nothing has to be looked up after that.
        self.answer(state="missing", respondent_kind="agent")
        self.assertEqual(self.shown(), ("covered", "person_said", None, "unconfirmed"))
        self.c.db.execute("DELETE FROM events WHERE kind='guardrail_answer'")
        self.assertEqual(self.question("security.attack")["said"]["note"], self.WORD)

    def test_a_correction_taken_back_is_not_revived_by_the_versions_in_between(self):
        self.correct()
        self.correct("unknown")
        self.rolled_back(state="missing", respondent_kind="agent")
        self.forgetful(state="missing", respondent_kind="agent")
        found = self.question("security.attack")
        self.assertEqual((found["state"], found.get("said")), ("missing", None))

    def test_older_words_an_agent_repeated_do_not_replace_the_correction(self):
        old = self.said(at=core.now() - 90 * DAY)
        self.answer(evidence=[old])
        self.correct("missing")
        self.rolled_back(evidence=[old], respondent_kind="agent")
        self.forgetful(state="covered", evidence=[old], respondent_kind="agent")
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["said"]["note"]), ("missing", self.WORD))

    def test_after_a_rollback_only_a_newer_word_from_the_person_replaces_the_correction(self):
        day_old = self.said(at=core.now() - DAY, note="Nobody does that")
        for speak, state in (
                (lambda: self.forgetful(state="missing", evidence=[day_old], respondent_kind="agent"), "covered"),
                (lambda: self.forgetful(state="missing", why="We stopped", respondent_kind="human"), "missing")):
            with self.subTest(state):
                self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
                self.c.db.execute("DELETE FROM events WHERE kind='guardrail_answer'")
                self.correct()
                self.rolled_back(state="missing", respondent_kind="agent")
                with patch("time.time", lambda at=core.now() + 60: at):
                    speak()
                    self.assertIsNotNone(
                        self.c.need("guardrail_answer", answers.key("p", "security.attack"))["said"])
                    self.assertEqual(self.question("security.attack")["state"], state)

    def spoken_then_cited(self, last, statement_at, at, between=None):
        """A person speaks, 1.40.46 answers over it, and 1.40.48 then cites a statement of another date."""
        self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
        self.c.db.execute("DELETE FROM events WHERE kind='guardrail_answer'")
        with patch("time.time", lambda: at):
            self.correct()
            if last == "unknown":
                self.correct("unknown")
            self.rolled_back(state="missing", respondent_kind="agent")
            if between:
                between()
            cited = self.said(at=statement_at, note="Nobody does that")
        with patch("time.time", lambda: max(at, statement_at) + 5):
            self.forgetful(state="missing", evidence=[cited], respondent_kind="agent")
            # An agent that answers after it repeats what the record holds, without the statement.
            self.forgetful(state="missing", why="Found nothing", respondent_kind="agent")
            found = self.question("security.attack")
        return found["state"], found.get("said", {}).get("note")

    def test_a_statement_cited_after_a_rollback_counts_only_when_it_is_newer(self):
        at = core.now() - 100
        for last, kept in (("covered", ("covered", self.WORD)), ("unknown", ("missing", None))):
            for name, statement, expected in (("earlier", at - DAY, kept), ("same second", at, kept),
                                              ("newer", at + 1, ("missing", "Nobody does that"))):
                with self.subTest(last=last, statement=name):
                    self.assertEqual(self.spoken_then_cited(last, statement, at), expected)

    def test_a_direct_answer_on_the_older_version_outlasts_an_older_statement(self):
        at = core.now() - 100

        def between():
            with patch("time.time", lambda: at + 3):
                self.rolled_back(state="not_needed", why="We closed the site", respondent_kind="human")
                self.rolled_back(state="missing", respondent_kind="agent")

        self.assertEqual(self.spoken_then_cited("covered", at + 2, at, between), ("not_needed", "We closed the site"))

    def test_the_last_of_two_direct_words_in_one_second_counts(self):
        with patch("time.time", lambda at=core.now(): at):
            self.correct()
            self.correct("unknown")
            self.correct("not_needed")
            self.rolled_back(state="missing", respondent_kind="agent")
            self.forgetful(state="missing", respondent_kind="agent")
            self.assertEqual(self.question("security.attack")["state"], "not_needed")

    def test_a_check_cited_before_a_rollback_still_counts_after_a_new_correction(self):
        self.correct()
        record = self.c.need("guardrail_answer", answers.key("p", "security.attack"))
        self.c.put("guardrail_answer", record["id"], dict(record, checks=["unit"]), record["rev"])
        self.rolled_back(state="missing", respondent_kind="agent")
        with patch.object(corrections, "recall", lambda c, r: r):
            self.correct("covered", said="We still do")
            record = self.c.need("guardrail_answer", answers.key("p", "security.attack"))
            self.c.put("guardrail_answer", record["id"], {k: v for k, v in record.items() if k != "recalled"},
                       record["rev"])
        self.forgetful(state="missing", respondent_kind="agent")
        kept = answers.stored(self.c, self.c.need("project", "p"), "security.attack")
        self.assertEqual((kept["checks"], kept["said"]["note"]), (["unit"], "We still do"))

    def names(self):
        said = answers.stored(self.c, self.c.need("project", "p"), "security.attack")["said"]
        return {k: said.get(k, []) for k in ("private", "shared", "unrelated")}

    def test_names_that_came_with_a_correction_survive_every_order_of_versions(self):
        at, agent, person = core.now() - 100, dict(respondent_kind="agent"), dict(respondent_kind="human")
        older = [self.said(at=at - DAY, note="Nobody does that")]
        orders = dict(
            person_on_148=[(self.rolled_back, agent), (self.forgetful, person)],
            person_then_agent_on_148=[(self.rolled_back, agent), (self.forgetful, person), (self.forgetful, agent)],
            person_on_146_agent_on_148=[(self.rolled_back, person), (self.forgetful, dict(agent, evidence=older))],
            second_rollback=[(self.rolled_back, agent), (self.forgetful, person), (self.rolled_back, agent),
                             (self.forgetful, agent)])
        for name, steps in orders.items():
            with self.subTest(name):
                self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
                self.c.db.execute("DELETE FROM events WHERE kind='guardrail_answer'")
                with patch("time.time", lambda: at):
                    self.correct(look_for=["publicmon"], shared=True)
                    self.correct(look_for=["quietmon"])
                    record = self.c.need("guardrail_answer", answers.key("p", "security.attack"))
                    self.c.put("guardrail_answer", record["id"],
                               dict(record, said=dict(record["said"], unrelated=["unit"])), record["rev"])
                for i, (step, extra) in enumerate(steps, 1):
                    with patch("time.time", lambda moment=at + i: moment):
                        step(state="missing", why=f"Step {i}", **extra)
                kept = dict(private=["quietmon"], shared=["publicmon"], unrelated=["unit"])
                self.assertEqual(self.names(), kept)
                self.answer(state="missing", respondent_kind="agent")
                self.assertEqual(self.names(), kept)

    def test_a_name_keeps_the_place_it_was_given_last_through_a_rollback(self):
        for shared in (True, False):
            with self.subTest(shared=shared):
                self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
                self.c.db.execute("DELETE FROM events WHERE kind='guardrail_answer'")
                self.correct(look_for=["quietmon", "othermon"], shared=not shared)
                self.rolled_back(state="missing", respondent_kind="agent")
                with patch.object(corrections, "recall", lambda c, record: record):
                    self.correct(look_for=["quietmon"], shared=shared)
                last, first = ("shared", "private") if shared else ("private", "shared")
                self.assertEqual(self.names(), {last: ["quietmon"], first: ["othermon"], "unrelated": []})

    def test_after_a_rollback_other_projects_still_see_the_shared_names_and_no_others(self):
        self.c.call("project.adopt", dict(id="q", repos={"src": str(self.src)}, policy={}))

        def seen(project):
            found = self.c.call("quality.guardrails", dict(project=project))["areas"]["security"]["questions"]
            return next(q for q in found if q["id"] == "security.attack").get("look_for", [])

        self.correct(look_for=["alphamon"])
        self.correct(look_for=["betamon"], shared=True)
        self.rolled_back(state="missing", respondent_kind="agent")
        with patch.object(corrections, "recall", lambda c, record: record):
            self.correct(look_for=["gammamon"])
        for _ in range(2):
            self.assertEqual((set(seen("p")) >= {"alphamon", "betamon", "gammamon"}, seen("q")), (True, ["betamon"]))
            self.answer(state="missing", respondent_kind="agent")
        # Giving the name again without sharing it takes the sharing back.
        self.correct(look_for=["betamon"])
        self.assertEqual(seen("q"), [])

    def test_names_taken_back_with_a_correction_stay_gone_after_a_rollback(self):
        self.correct(look_for=["quietmon"])
        self.correct("unknown")
        self.rolled_back(state="missing", respondent_kind="agent")
        self.forgetful(state="missing", why="We stopped", respondent_kind="human")
        self.assertEqual(self.names(), dict(private=[], shared=[], unrelated=[]))

    def test_after_a_rollback_a_stand_in_still_knows_what_was_said_about_its_question(self):
        self.commit(**{"scan.yml": WORKFLOW})
        ask = dict(ask="Has anyone attacked the site?", replaces="security.attack", respondent_kind="agent")
        words = self.said(at=core.now() - 90 * DAY)
        for evidence, state in ((lambda: self.said(), "partial"), (self.cite, "unknown")):
            with self.subTest(state):
                self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
                self.c.db.execute("DELETE FROM events WHERE kind='guardrail_answer'")
                self.answer(evidence=[words])
                self.correct("partial" if state == "partial" else "missing")
                self.answer("security.pentest", "missing", **ask)
                with patch("time.time", lambda at=core.now() + 60: at):
                    self.rolled_back("security.pentest", "covered", evidence=[evidence()], **ask)
                    found = self.question("security.pentest")
                self.assertEqual((found["state"], found["said"]["note"]), (state, self.WORD))
                if state == "unknown":
                    self.assertEqual(found["said"]["standing"], "disagreement")

    def test_words_heard_before_a_withdrawal_are_not_new_when_cited_again(self):
        self.rolled_back(evidence=[self.said(at=core.now() - 90 * DAY)])
        self.correct("unknown")
        self.correct("missing")
        with patch("time.time", lambda at=core.now() + 60: at):
            self.answer(evidence=[self.said(at=core.now() - 1)], respondent_kind="agent")
            found = self.question("security.attack")
        self.assertEqual((found["state"], found["said"]["note"]), ("unknown", self.WORD))

    def test_a_damaged_latest_event_leaves_the_current_answer_in_place(self):
        self.correct()
        self.rolled_back(state="missing", respondent_kind="agent")
        self.rolled_back(state="missing", why="Looked twice", respondent_kind="agent")
        self.c.db.execute("UPDATE events SET data='{not json' WHERE seq=(SELECT max(seq) FROM events "
                          "WHERE kind='guardrail_answer')")
        found = self.question("security.attack")
        self.assertEqual((found["revision"], found["why"], found["said"]["note"]), (3, "Looked twice", self.WORD))
        self.answer(state="missing", expected=found["revision"], respondent_kind="agent")

    def test_an_update_keeps_the_last_word_when_the_clock_stepped_back(self):
        """Everything here was recorded by 1.40.48. Nothing was rolled back."""
        at = core.now() - 100

        def record(moment, step):
            with patch("time.time", lambda: moment), patch.object(corrections, "recall", lambda c, record: record):
                step()
                kept = self.c.need("guardrail_answer", answers.key("p", "security.attack"))
                if kept.pop("recalled", None):
                    self.c.put("guardrail_answer", kept["id"], kept, kept["rev"])

        ahead = [self.said(at=at + 20, note="Nobody does that")]
        for name, first, second, expected in (
                ("another answer", self.correct, lambda: self.correct("missing", said="We stopped"), "We stopped"),
                ("taken back", self.correct, lambda: self.correct("unknown"), None),
                ("after a statement dated ahead", lambda: self.answer(evidence=ahead, respondent_kind="agent"),
                 lambda: self.correct("missing", said="We stopped"), "We stopped")):
            with self.subTest(name):
                self.c.db.execute("DELETE FROM records WHERE kind='guardrail_answer'")
                self.c.db.execute("DELETE FROM events WHERE kind='guardrail_answer'")
                record(at, first)
                record(at + 5 if "ahead" in name else at - 1, second)
                self.assertEqual(self.question("security.attack").get("said", {}).get("note"), expected)

    def test_a_newer_statement_a_stand_in_passed_on_still_counts_there(self):
        ask = dict(ask="Has anyone attacked the site?", replaces="security.attack", respondent_kind="agent")
        self.correct()
        self.answer("security.pentest", "missing", **ask)
        with patch("time.time", lambda at=core.now() + 60: at):
            self.rolled_back("security.pentest", "missing", **ask)
            newer = self.said(at=core.now() - 5, note="We stopped")
            self.forgetful("security.pentest", "missing", evidence=[newer], **ask)
            kept = answers.stored(self.c, self.c.need("project", "p"), "security.pentest")
        self.assertEqual((kept["said"]["state"], kept["said"]["note"]), ("missing", "We stopped"))

    def test_a_damaged_event_does_not_take_the_report_down(self):
        self.correct()
        self.rolled_back(state="missing", respondent_kind="agent")
        for data in ("{not json", '{"schema": 1}', "[]"):
            with self.subTest(data):
                self.c.db.execute("INSERT INTO events(kind,id,actor,at,data,prev,hash) VALUES(?,?,?,?,?,?,?)", (
                    "guardrail_answer", answers.key("p", "security.attack"), "owner", core.now(), data, "", ""))
                self.assertEqual(self.question("security.attack")["said"]["note"], self.WORD)

    def test_what_was_said_about_a_deleted_answer_stays_gone(self):
        self.correct()
        self.c.delete("guardrail_answer", answers.key("p", "security.attack"))
        self.rolled_back(state="missing", respondent_kind="agent")
        self.assertNotIn("said", self.question("security.attack"))

    def test_a_correction_survives_a_rollback_to_a_version_that_does_not_know_it(self):
        self.correct()
        self.rolled_back(state="missing", why="Found nothing", respondent_kind="agent")
        self.rolled_back(state="missing", why="Still nothing", respondent_kind="agent")
        # Nobody told those agents what the person said, so an agent still has to look for it.
        found = self.question("security.attack")
        self.assertEqual(self.shown(), ("covered", "person_said", "look", "unchecked"))
        self.assertEqual((found["said"]["note"], found["recorded"], found["why"], found["revision"]),
                         (self.WORD, "missing", "Still nothing", 3))
        self.answer(state="missing", why="Looked where they said", respondent_kind="agent")
        self.assertEqual(self.shown(), ("covered", "person_said", None, "unconfirmed"))
        kept = self.c.need("guardrail_answer", answers.key("p", "security.attack"))
        self.assertEqual(kept["said"]["note"], self.WORD)

    def test_evidence_found_during_a_rollback_is_shown_beside_the_correction(self):
        self.commit(**{"scan.yml": WORKFLOW})
        self.correct("missing")
        self.rolled_back(evidence=[self.cite()], respondent_kind="agent")
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["said"]["standing"], found["recorded"]),
                         ("unknown", "disagreement", "covered"))

    def test_what_a_person_says_during_a_rollback_is_their_last_word(self):
        self.correct()
        with patch("time.time", lambda at=core.now() + 60: at):
            self.rolled_back(state="missing", why="We stopped doing that", respondent_kind="human")
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["said"]["note"]), ("missing", "We stopped doing that"))

    def test_a_correction_taken_back_stays_taken_back_after_a_rollback(self):
        self.correct()
        self.correct("unknown")
        self.rolled_back(state="missing", respondent_kind="agent")
        self.assertNotIn("said", self.question("security.attack"))
        # One that a rollback hid can be taken back too, or corrected again.
        self.correct(question="running.alarms")
        self.rolled_back("running.alarms", "missing", respondent_kind="agent")
        self.correct("unknown", "running.alarms")
        self.assertEqual(self.shown("running.alarms")[0], "missing")
        self.assertNotIn("said", self.question("running.alarms"))

    def test_a_correction_hidden_by_a_rollback_follows_its_question(self):
        self.correct()
        self.rolled_back(state="missing", respondent_kind="agent")
        self.answer("security.pentest", "missing", ask="Has anyone attacked the site?", replaces="security.attack",
                    respondent_kind="agent")
        self.assertEqual(self.question("security.pentest")["said"]["note"], self.WORD)

    def test_an_answer_recorded_by_an_earlier_version_is_shown_and_kept(self):
        def released(name):
            record = self.c.need("guardrail_answer", answers.key("p", name))
            for field in ("said", "own", "seen", "heard", "checks", "recalled"):
                record.pop(field, None)
            self.c.db.execute("UPDATE records SET data=? WHERE kind='guardrail_answer' AND id=?",
                              (json.dumps(record), record["id"]))
            # Its history does not know corrections either.
            self.c.db.execute("DELETE FROM events WHERE kind='guardrail_answer' AND id=?", (record["id"],))

        self.answer(evidence=[self.said()])
        self.answer("security.pentest", "missing", ask="Has anyone attacked the site?", replaces="security.attack")
        released("security.attack")
        released("security.pentest")
        self.assertEqual(self.shown("security.pentest"), ("covered", "person_said", "look", "unchecked"))
        self.answer("security.pentest", "missing")
        self.assertEqual(self.shown("security.pentest")[::3], ("covered", "unconfirmed"))
        self.answer("security.pentest", "missing", evidence=[self.said(at=core.now() - DAY + 5)])
        self.assertEqual(self.question("security.pentest")["said"]["state"], "covered")
        self.correct("missing", "security.pentest", said="They stopped")
        self.assertEqual(self.question("security.pentest")["said"]["note"], "They stopped")

    def test_taking_back_a_correction_leaves_no_earlier_answer_unmarked(self):
        self.answer(state="not_needed", why="We do not need that", respondent_kind="human")
        self.correct()
        self.correct("unknown")
        self.assertEqual(self.shown(), ("unknown", "recorded", "look", None))

    def test_an_unsure_agent_or_one_lost_proof_is_not_a_disagreement(self):
        self.correct()
        self.commit(**{"scan.yml": WORKFLOW, "two.yml": WORKFLOW})
        self.answer(state="unknown", evidence=[self.cite()])
        self.assertEqual(self.shown()[::3], ("covered", "unconfirmed"))
        self.answer(evidence=[self.cite(), self.cite(path="two.yml")])
        self.commit(**{"two.yml": "nothing here\n"})
        self.assertEqual(self.shown(), ("covered", "person_said", "recheck", "unconfirmed"))

    def test_nobody_is_asked_again_while_proof_agrees(self):
        self.correct()
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer(evidence=[self.cite()])
        with patch("guardrail_corrections.now", return_value=core.now() + 200 * DAY):
            self.assertEqual(self.shown(), ("covered", "recorded", None, "agrees"))

    def test_a_ticket_waiting_for_approval_stays_in_sight(self):
        self.answer(state="missing", options=OPTIONS)
        self.choose("agent")
        self.correct("partial")
        self.assertEqual(self.steps("approve"), ["security.attack"])
        self.assertIn("security.attack", self.steps("look"))
        with patch("guardrail_corrections.now", return_value=core.now() + 200 * DAY):
            self.assertEqual((self.steps("ask"), self.steps("approve")), (["security.attack"], ["security.attack"]))

    def test_a_correction_without_a_current_scan_is_not_undone_by_the_next_one(self):
        self.commit(**{"payments.py": "x = 1\n"})
        with patch("guardrail_inventory.parser", lambda: "other"):
            self.assertNotEqual(self.view()["index"], "current")
            self.correct("not_needed", "behavior.proof")
        self.c.call("ontology.index", dict(project="p"))
        self.assertEqual(self.shown("behavior.proof")[0], "not_needed")

    def test_the_report_counts_how_often_people_had_to_step_in(self):
        self.answer(state="missing"), self.correct()
        self.answer("load.speed", "missing"), self.correct("missing", "load.speed")
        self.answer("load.capacity", "missing"), self.answer("load.capacity", evidence=[self.said()])
        self.correct(question="running.alarms")
        self.answer("code.types", "missing")
        self.assertEqual(self.view()["people"], dict(confirmed=1, corrected=2, told=1, unreviewed=1))
        self.answer(state="missing"), self.answer("load.capacity", "missing")
        self.assertEqual(self.view()["people"]["corrected"], 2)

    def test_a_correction_can_be_taken_back(self):
        self.answer(state="missing")
        with self.code("nothing_to_withdraw"):
            self.correct("unknown")
        self.correct()
        self.correct("unknown")
        self.assertEqual(self.shown(), ("missing", "recorded", "offer", None))

    def test_a_correction_is_checked_like_any_other_answer(self):
        bad = [(dict(question="security.nope"), "invalid_question"), (dict(state="fine"), "invalid_correction"),
               (dict(look_for=["https://x.example"]), "invalid_correction"), (dict(look_for=["a1"] * 6), "invalid_correction"),
               (dict(until=core.now() - 1), "invalid_evidence_dates"), (dict(said=" "), "invalid_correction"),
               (dict(shared="yes"), "invalid_correction"), (dict(expected=4), "stale_revision")]
        for change, code in bad:
            with self.subTest(change), self.code(code):
                self.correct(**change)
        self.c.role = "worker"
        with self.code("denied"):
            self.correct()


class Readiness(Case):
    def test_a_mission_depends_on_an_area_only_when_asked(self):
        self.start()
        self.c.call("mission.set", dict(project="p", id="safe", title="Keep attackers out",
                                        needs=[dict(kind="guardrail", id="access")]))
        def check():
            return self.c.call("mission.status", dict(project="p", id="safe"))["missions"][0]["checks"][0]
        self.assertEqual((check()["state"], check()["owner"]), ("unknown", "agent"))
        self.answer("access.accessible", "missing", options=OPTIONS)
        self.assertEqual((check()["state"], check()["owner"]), ("blocked", "human"))
        self.choose("agent", "access.accessible")
        self.assertEqual((check()["owner"], check()["next"]),
                         ("human", "Approve or cancel the ticket opened for the chosen option."))
        self.answer("access.accessible", "covered", evidence=[self.said()])
        self.assertEqual(check()["state"], "ready")
        with self.code("invalid_need"):
            self.c.call("mission.set", dict(project="p", id="other", title="Other",
                                            needs=[dict(kind="guardrail", id="gitleaks")]))


    def test_people_and_agents_each_see_their_own_work(self):
        self.start()
        self.c.call("mission.set", dict(project="p", id="safe", title="Keep attackers out",
                                        needs=[dict(kind="guardrail", id="security")]))
        self.answer(state="missing", options=OPTIONS)
        self.choose("agent")
        status = self.c.call("mission.status", dict(project="p", id="safe"))
        self.assertEqual([[r["reason"] for r in status[who] if r["kind"] == "guardrail"] for who in ("human", "agent")],
                         [["guardrail_decision"], ["guardrail_evidence"]])

    def test_work_that_returns_to_an_agent_opens_a_ticket(self):
        self.start()
        self.commit(**{"scan.yml": WORKFLOW})
        self.answer("access.accessible", "partial", evidence=[self.cite()], options=OPTIONS)
        self.c.call("mission.set", dict(project="p", id="safe", title="Usable by everyone",
                                        needs=[dict(kind="guardrail", id="access")]))
        def opened():
            self.c.call("mission.scan", dict(project="p"))
            return [t for t in self.c.all("ticket") if "guardrail" in t["title"]]
        self.assertEqual(opened(), [])
        self.commit(**{"scan.yml": "nothing here\n"})
        ticket, = opened()
        self.assertIs(ticket["authorized"], False)
        self.assertEqual(len(opened()), 1)

    def test_one_report_reads_the_answers_once(self):
        self.start()
        self.c.call("mission.set", dict(project="p", id="all", title="Everything",
                                        needs=[dict(kind="guardrail", id=area) for area in AREAS]))
        with patch.object(answers, "view", wraps=answers.view) as view:
            self.c.call("mission.status", dict(project="p", id="all"))
        self.assertEqual(view.call_count, 1)


class Interfaces(unittest.TestCase):
    def test_the_command_and_read_only_tool_agree(self):
        f = Factory()
        self.addCleanup(f.close)
        app = f.home / "sample"
        repo(app, {"scan.yml": WORKFLOW})
        f("project.adopt", id="garden", repos={"app": str(app)}, policy=dict(static_only=True))
        answer = dict(project="garden", question="security.attack", state="covered", why="A scanner probes staging",
                       evidence=[dict(kind="source", repo="app", path="scan.yml", line=2,
                                      revision=git(app, "rev-parse", "HEAD"))])
        first = f.rpc(dict(op="guardrail.assess", request="answer-1", args=answer), expected=True)
        self.assertEqual(f.rpc(dict(op="guardrail.assess", request="answer-1", args=answer), expected=True), first)
        view = f("quality.guardrails", project="garden")
        f("mission.set", project="garden", id="safe", title="Keep attackers out",
          needs=[dict(kind="guardrail", id="security")])
        view["next"] = f("quality.guardrails", project="garden")["next"]
        reply = test_quality_mcp.QualityTools().exchange(f, [
            ("tools/call", dict(name="quality_guardrails")),
            ("tools/call", dict(name="mission_status", arguments=dict(project="garden", id="safe"))),
        ])
        self.assertIn("guardrail_evidence", json.dumps(reply[4]["result"]["structuredContent"]))
        self.assertEqual(reply[3]["result"]["structuredContent"], view)
        found, = [q for q in view["areas"]["security"]["questions"] if q["id"] == "security.attack"]
        self.assertEqual(found["state"], "covered")


if __name__ == "__main__":
    unittest.main()
