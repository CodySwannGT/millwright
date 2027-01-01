"""Bounded observations of properties, collected alongside the existing quality inventory.

These are leads for an agent. A tool name missing from this list proves nothing.

Never run project code or export commands, matched text, arguments or rule settings.
The source index establishes declarations only. Verification belongs to the controller.
"""
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import re

from core import digest
import quality_inventory as inventory

SCHEMA = 1
LIMIT = 6
# Several tools observe several properties. The rule or threshold can be more
# specific than its tool. Neither a tool name nor a workflow establishes authority.
TOOLS = {
    "style": "lint eslint oxlint stylelint rubocop biome ruff flake8 pylint clippy swiftlint golangci-lint checkstyle",
    "format": "format prettier black rustfmt clang-format swiftformat dprint editorconfig oxfmt",
    "types": "tsc tsconfig typecheck type-check mypy pyright phpstan psalm sorbet",
    "build": "build compile",
    "structure": "architecture dependency-cruiser madge complexity max-depth max-lines max-params boundaries",
    "unused": "knip depcheck no-unused-vars unused-imports no-unused-modules vulture deadcode periphery "
              "machete cargo-machete udeps cargo-udeps dead_code unused",
    "tests": "test pytest unittest rspec jest vitest",
    "effectiveness": "mutant stryker mutation mutmut",
    "coverage": "codecov nycrc c8rc coveragerc simplecov coverage vitest-coverage",
    "credentials": "gitleaks gitguardian",
    "dependencies": "audit pip-audit cargo-audit dependabot renovate",
    "static_analysis": "static-analysis semgrep sonar sonarscanner sonarcloud bandit brakeman checkov shellcheck actionlint",
    "traceability": "commitlint commitizen",
    # A comment linter shows that a comment exists, never that it is true or useful.
    "comments": "jsdoc eslint-plugin-jsdoc interrogate pydocstyle yard rubocop-yard",
    "journeys": "playwright cypress maestro webdriverio",
    "accessibility": "axe axe-core pa11y jsx-a11y",
    "performance": "lighthouse k6 locust artillery autocannon",
    "ratchet": "ratchet",
    "recovery": "rollback restore-drill",
    "monitoring": "alertmanager prometheus datadog",
    "external_review": "",
    "custom": "",
}
_BY_NAME = {name: prop for prop, names in TOOLS.items() for name in names.split()}
# What a starter may have before the tool: options, and for a few of them a value of their own.
_OPTIONS = (r"(?:\s+(?:--?(?:with|python|group|extra|package|directory|project|filter|env-file|prefix|p|C|f)(?:=|\s+)[^\s-]\S*"
            r"|--?[A-Za-z][\w-]*(?:=\S*)?))*")
# A program of the project itself is no tool, whatever it is called: go run ./cmd/audit.
_EXEC = re.compile(r"(?:^|[;&|]\s*)(?:\w+=(?:\"[^\"]*\"|'[^']*'|[^\s\"'(`]*)\s+)*"
                   r"(?:(?:go run" + _OPTIONS + r"(?=\s+[^.\s-])"
                   r"|(?:(?:npm|pnpm|yarn|bun)(?:" + _OPTIONS + r"\s+run)?|npx|make|cargo(?: \+[\w.-]+)?|bundle exec|"
                   r"(?:uv|poetry|pipx|swift|mint) run|uvx|go tool)" + _OPTIONS +
                   r"|python[.0-9]* (?:-[A-Za-z]+ )*-[A-Za-z]*m|exec)\s+){0,3}(?:[.\w/-]+/)?([a-z0-9][\w.-]*)"
                   r"(?![\w.=-]|\s+(?:install|init|--version)\b)(?=(?:\s+([a-z-]+))?)", re.I)
# The name of a server program as well. Only this use of it is the tool.
_ONLY_WITH = {"periphery": "scan"}
_ALLOWED = re.compile(r"""\blevel\s*=\s*["']allow["']""")
_FLOOR = re.compile(r"(?<![\w-])--cov-fail-under(?:=|\s+)(\d{1,6}(?:\.\d{1,6})?)(?=\s|$|['\"])")
_RUN = re.compile(r"^\s*(?:-\s*)?(?:run|script|command|uses):\s*(.*)")
_THRESHOLD = re.compile(r"(?:coverage|fail[_-]under|cov-fail-under|^(?:branches|functions|statements|lines)$)", re.I)
_TEST = re.compile(r"(?:^|/)(?:tests?/|spec/|__tests__/|test_[^/]+\.py$)|[._](?:test|spec)\.[^/]+$|_test\.go$")
# Consequence hints only, never a project classification or a permission.
_HINTS = {
    "money": r"payments?|payroll|billing|refunds?|checkout|invoices?|charges?|transactions?",
    "identity": r"auth(?:entication|orization)?|logins?|sessions?|identity|permissions?",
    "personal_data": r"personal.data|pii|patient|contacts?|inquir(?:y|ies)|profiles?",
    "public": r"public|routes?|endpoints?|webhooks?|visitors?",
    "storage": r"migrations?|backups?|restore|storage|schemas?",
}
_WORDS = {k: re.compile(r"(?:^|[^a-z0-9])(?:" + v + r")(?=$|[^a-z0-9])", re.I) for k, v in _HINTS.items()}


def hints(text):
    return {k for k, pattern in _WORDS.items() if pattern.search(text)}


def _stage(path):
    if inventory._WORKFLOW.search(path) or path.endswith((".gitlab-ci.yml", "Jenkinsfile")):
        return "workflow"
    if inventory._HOOK.search(path):
        return "push" if "pre-push" in path else "commit" if "commit" in path else "hook"
    return "repository"


def _properties(row, text):
    key = row["id"].lower()
    if row["kind"] == "threshold" and _THRESHOLD.search(key):
        return {"coverage"}
    # To a linter it means switched off. In a list of what a project checks it can mean the opposite.
    if row["tool"] != "quality" and (row.get("value") == "allow" or _ALLOWED.search(text)):
        return set()
    ids = [key, key.rsplit("/", 1)[-1], key.partition("/")[0]]
    if row["kind"] in ("rule", "threshold", "policy"):
        ids.append(row["tool"].lower())
    return {_BY_NAME[k] for k in ids if k in _BY_NAME}


def _line(raw, no):
    lines = raw.decode(errors="replace").splitlines()
    return lines[no - 1] if 0 < no <= len(lines) else ""


def parser():
    """An index from an older parser is a request to refresh, never current evidence."""
    import quality_native
    import quality_packs

    return digest([digest(Path(path).read_bytes()) for path in
                   (__file__, inventory.__file__, quality_native.__file__, quality_packs.__file__)])


def _config(path):
    # Inventory also finds examples, comments and tool implementations in ordinary
    # code. Keep that broad search separate from declarations in a control file.
    family = inventory.family(path)
    return (family and not _TEST.search(path) and
            (family not in ("quality", "manifest") or
             path.endswith((".json", ".jsonc", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".xml"))
             or ".config." in path))


def _commands(path, text, stage):
    """Recover common literal commands only. Never interpret shell or expand substitutions."""
    if path.rsplit("/", 1)[-1] == "package.json":
        package = json.loads(text)
        scripts = package.get("scripts", {}) if isinstance(package, dict) else None
        if not isinstance(scripts, dict):
            raise ValueError
        for command in scripts.values():
            if not isinstance(command, str):
                raise ValueError
            # Script keys and descriptions do not establish what the command does.
            yield None, command
        return
    block = None
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith(("#", "//")):
            continue
        if stage == "workflow":
            indent = len(raw) - len(raw.lstrip())
            if block is None or indent <= block:
                block = None
                match = _RUN.match(raw)
                if not match:
                    continue
                line = match[1].strip()
                if line in ("|", ">", "|-", ">-"):
                    block = indent + (2 if raw.lstrip().startswith("-") else 0)
                    continue
        elif stage == "repository" and not raw.startswith("\t"):
            continue
        yield no, line


def capture(files, report, repository=None, native=None):
    """Keep bounded references for the operator and count every recognized source."""
    evidence = defaultdict(list)
    totals, weak, zero_floors = Counter(), Counter(), Counter()
    languages = set()
    tools = defaultdict(set)
    paths = set()
    unknown = len(report["gaps"]) + len(report["skipped"])

    def add(prop, path, line, tool, *, threshold=None, setting=None, zero=False, nonblocking=False):
        totals[prop] += 1
        tools[prop].add(tool)
        if zero:
            zero_floors[prop] += 1
        if zero or nonblocking:
            weak[prop] += 1
        if len(evidence[prop]) >= LIMIT and not zero:
            return
        item = dict(stage=_stage(path), line=line, tool=tool, authority="unconfirmed",
                    control="unknown", path_digest=digest(path), source=report["files"].get(path))
        if threshold is not None:
            item["threshold"] = threshold
            item["setting"] = digest([path, setting, tool])
        if zero:
            item["reason"] = "zero_floor"
        elif nonblocking:
            item["reason"] = "exception"
        if not item["source"]:
            item["source"] = digest(files[path])
        if zero:
            evidence[prop].insert(0, item)
            del evidence[prop][LIMIT:]
        else:
            evidence[prop].append(item)

    exceptions = {(r["path"], r["line"]) for r in report["rules"] if r["kind"] == "exception"}
    for row in report["rules"]:
        if row["kind"] not in ("rule", "threshold", "policy") or not _config(row["path"]):
            continue
        path, line = row["path"], row["line"]
        threshold = row.get("value") if row["kind"] == "threshold" else None
        if type(threshold) not in (int, float) or not math.isfinite(threshold):
            threshold = None
        tool = row["tool"].lower()
        for prop in sorted(_properties(row, _line(files[path], line) if row["tool"] == "manifest" else "") or {"custom"}):
            add(prop, path, line, tool if tool in _BY_NAME else "declaration", threshold=threshold,
                setting=row["id"], zero=prop == "coverage" and threshold == 0,
                nonblocking=(path, line) in exceptions)

    # Inventory already knows lint and threshold syntax. Count partial reads.
    import quality_native
    import quality_packs

    adapters = {digest(spec): spec for spec in (native or {}).values()}
    applicable = set()
    budget = 2 * 1024**2
    for path in sorted(files):
        if inventory._PRIVATE.search(path):
            continue
        for selector, spec in adapters.items():
            if selector not in applicable and quality_native.matches(spec, f"{repository}/{path}"):
                applicable.add(selector)
        for pack in quality_packs.SUFFIXES:
            if quality_packs._matches(pack, path):
                languages.add(pack)
        if not path.startswith(("docs/", "vendor/", "node_modules/")):
            paths.update(hints(path))
        if _TEST.search(path) and inventory._SOURCE.search(path):
            add("tests", path, 1, "test_source")
        stage = _stage(path)
        filename = path.rsplit("/", 1)[-1]
        config = filename in ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")
        if stage == "repository" and not config and filename not in ("Makefile", "package.json"):
            continue
        raw = files[path]
        if len(raw) > min(budget, 256 * 1024):
            unknown += 1
            continue
        budget -= len(raw)
        try:
            text = raw.decode()
            if config:
                for no, line in enumerate(text.splitlines(), 1):
                    if line.strip().startswith(("addopts", "--")):
                        for floor in _FLOOR.findall(line):
                            add("coverage", path, no, "pytest", threshold=float(floor), zero=float(floor) == 0)
                continue
            for no, command in _commands(path, text, stage):
                if len(command) > 4096:
                    unknown += 1
                    continue
                found = {m[1].lower() for m in _EXEC.finditer(command.strip(" @-'\""))
                         if _ONLY_WITH.get(m[1].lower()) in (None, (m[2] or "").lower())} & _BY_NAME.keys()
                nonblocking = (path, no) in exceptions or bool(re.search(r"\|\|\s*(?:true|:)", command))
                for name in sorted(found):
                    add(_BY_NAME[name], path, no, name, nonblocking=nonblocking)
                for floor in _FLOOR.findall(command):
                    add("coverage", path, no, "pytest", threshold=float(floor), zero=float(floor) == 0)
                if not found:
                    add("custom", path, no, "command", nonblocking=nonblocking)
        except (ValueError, RecursionError):
            unknown += 1
    return dict(schema=SCHEMA, parser=parser(), revision=report["revision"], hints=sorted(paths), unresolved=unknown,
                sources=dict(evidence), counts=dict(totals), weak=dict(weak),
                tools={prop: sorted(names) for prop, names in tools.items()},
                languages=sorted(languages), native=sorted(applicable), zero_floors=dict(zero_floors))


def _floor(record):
    # Only compare the sole observed coverage setting across the same configuration.
    if record["counts"].get("coverage") == 1:
        item, = record["sources"]["coverage"]
        if item.get("threshold", -1) >= 0 and item.get("setting"):
            return item


def changes(c, project, records):
    """Keep the last source transition, including when an operator indexes a second time."""
    from core import Error

    old = c.get("index", project, {})
    if not old.get("readiness"):
        return
    try:
        data = json.loads(c.read(old["readiness"]))
        prior = data.get("guardrails", {})
        if (not prior or prior.keys() != records.keys()
                or {k: r["revision"] for k, r in prior.items()} != old["sources"]
                or any(prior[k].get("parser") != r["parser"] for k, r in records.items())):
            return
        if all(prior[k]["revision"] == r["revision"] for k, r in records.items()):
            return data.get("guardrail_changes")
        rows = []
        for name, row in sorted(records.items()):
            before = prior[name]
            if before["revision"] == row["revision"]:
                continue
            for prop in sorted(before["counts"].keys() - row["counts"].keys()):
                rows.append(dict(repository=name, property=prop, change="no_longer_observed",
                                 incomplete=bool(row["unresolved"])))
            a, b = _floor(before), _floor(row)
            if a and b and a["setting"] == b["setting"] and a["threshold"] > b["threshold"]:
                rows.append(dict(repository=name, property="coverage", change="lower_floor",
                                 before=a["threshold"], after=b["threshold"], setting=a["setting"]))
        return dict(previous=old["sources"], observations=rows)
    except (Error, KeyError, TypeError, OSError, ValueError):
        return
