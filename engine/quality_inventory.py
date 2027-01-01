"""Static quality inventory over a caller-supplied snapshot.

Inputs are untrusted bytes. No imports from the snapshot, interpreter, config
evaluation, filesystem, VCS, network or package resolver. A location is a
declaration or lexical observation, never a claim of enforcement. Keep even
unknown and dynamic files pinned by full content hash. Only rule vocabulary,
simple setting values and source coordinates leave the parser, never code,
command strings, exception justifications or match text.
"""

import hashlib
import json
import posixpath
import re
from collections import Counter, deque
from collections.abc import Mapping
from pathlib import PurePosixPath


def _sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


_PRIVATE = re.compile(
    r"(^|/)(?:\.git|\.env(?:[.].*)?|\.npmrc|\.netrc|\.sentryclirc|\.pypirc|\.aws|id_rsa|"
    r"credentials(?:\.\w+)?|secrets?\.(?:ya?ml|json)|[^/]+\.(?:pem|der|pfx|key|p12|jks))(/|$)",
    re.I,
)
_SOURCE = re.compile(
    r"\.(?:[cm]?[jt]sx?|[jct]s|vue|svelte|astro|rb|rake|erb|pyi?|rs|sql|go|swift|scala|java|kt[s]?|"
    r"sh|bash|zsh|c|cc|cpp|h|cs|php|m|css|scss|sass|html|less|mdx|exs?|dart|ya?ml|graphql|lua|"
    r"tf|jsonc?|toml|xml|gradle|groovy)$",
    re.I,
)
# Names describe tool families and discovery points, not a policy or list of allowed checks.
_TOOLS = (
    "eslint",
    "oxlint",
    "stylelint",
    "commitlint",
    "tslint",
    "markdownlint",
    "textlint",
    "lintstaged",
    "yamllint",
    "actionlint",
    "shellcheck",
    "sqlfluff",
    "sqlint",
    "swiftlint",
    "ktlint",
    "detekt",
    "hadolint",
    "htmlhint",
    "jshint",
    "cspell",
    "spellcheck",
    "rubocop",
    "reek",
    "brakeman",
    "standardrb",
    "erb_lint",
    "erblint",
    "haml-lint",
    "prettier",
    "biome",
    "dprint",
    "oxfmt",
    "editorconfig",
    "knip",
    "depcheck",
    "dependency-cruiser",
    "madge",
    "jscpd",
    "ast-grep",
    "semgrep",
    "sonar",
    "gitleaks",
    "gitguardian",
    "trivy",
    "snyk",
    "dangerfile",
    "coderabbit",
    "commitizen",
    "vale",
    "tsconfig",
    "pyright",
    "ruff",
    "pylint",
    "flake8",
    "mypy",
    "black",
    "isort",
    "bandit",
    "pycodestyle",
    "golangci",
    "golint",
    "staticcheck",
    "clippy",
    "rustfmt",
    "checkstyle",
    "pmd",
    "spotbugs",
    "phpstan",
    "psalm",
    "swiftformat",
    "clang-tidy",
    "clang-format",
    "tflint",
    "checkov",
    "tfsec",
    "spectral",
    "graphql-eslint",
    "lint-staged",
    "husky",
    "lefthook",
    "pre-commit",
    "overcommit",
    "codecov",
    "nycrc",
    "c8rc",
    "simplecov",
    "mutant",
    "stryker",
    "coveragerc",
    "jest",
    "vitest",
    "vitest-coverage",
)
_TOOL_NAME = re.compile(
    r"(?:^|[./_-])("
    + "|".join(map(re.escape, sorted(_TOOLS, key=len, reverse=True)))
    + r")(?:rc|ignore)?(?=[./_-]|$)",
    re.I,
)
_NATIVE = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "cargo.toml",
        "setup.cfg",
        "tox.ini",
        "gemfile",
        "rakefile",
        "makefile",
        "justfile",
        "taskfile.yml",
        "build.gradle",
        "pom.xml",
        "deno.json",
        "deno.jsonc",
        "composer.json",
        "build.gradle.kts",
        ".gitlab-ci.yml",
        "jenkinsfile",
        ".travis.yml",
        "azure-pipelines.yml",
        ".lisa.config.json",
        ".lisaignore",
        ".auditignore",
        ".audit-exceptions.json",
        "sgconfig.yml",
        "sgconfig.yaml",
        ".checkov.yml",
        ".pre-commit-config.yaml",
        ".golangci.yml",
        "analysis_options.yaml",
    }
)
_CONTROL = re.compile(
    r"(?:^|[./_-])(?:lint(?:er|ing|ers|rc)?|lint[-_.]staged|style[-_.]?(?:check|rules?)|code[-_.]?(?:style|quality)|"
    r"quality|check(?:s)?|ratchet|thresholds?|guardrails?|gates?|policy|policies|controls?|guard|"
    r"architecture|boundaries|forbidden|suppressions?|waivers?|exceptions?|conformance|"
    r"required-checks?|coverage|mutation|format(?:ter)?|ruleset|static[-_.]analysis)(?:[./_-]|$)",
    re.I,
)
_LOCAL = re.compile(r"(?:^|[./_-])(?:local|override[s]?|overlay[s]?|custom|extra)(?:$|[./_-])", re.I)
_EXCEPTION = re.compile(
    r"(?:exception|waiver|suppress|ignore|exclude|allowlist|denylist|whitelist|blacklist|"
    r"skipp?ed|exempt|baseline|_todo\.|disable|allowed(?:methods|patterns))",
    re.I,
)
_THRESHOLD = re.compile(
    r"(?:^max|^min(?:imum)?(?:[_A-Z-]|$)|threshold|budget|complexity|limit|tolerance|floor|"
    r"warnings|coverage|branches|statements|functions|lines|depth|length|severity|count|score|percent)",
    re.I,
)
_SCRIPT = re.compile(
    r"(?<!\w)(?:lint(?:-staged)?|oxlint|eslint|stylelint|prettier|biome|rubocop|"
    r"reek|brakeman|ast-grep|sg\s+scan|knip|tsc|typecheck|type-check|yamllint|shellcheck|"
    r"actionlint|gitleaks|sonar(?:cloud|scanner)?|checkstyle|commitlint|coverage|mutation|"
    r"ruff|clippy|golangci-lint|flake8|mypy|pylint|swiftlint|semgrep|format|"
    r"quality|ratchet|architecture|static-analysis)(?!\w)",
    re.I,
)
_SCRIPT_BUDGET = re.compile(
    r"--((?:max|min|fail|coverage|threshold|warnings)[a-zA-Z0-9-]*)[= ]+(-?\d+(?:\.\d+)?)"
)
_HOOK = re.compile(r"(?:^|/)(?:\.husky|\.githooks|git-hooks|\.lefthook|hooks|lefthook[^/]*)(?:/|$)", re.I)
_WORKFLOW = re.compile(
    r"(?:^|/)(?:\.github/(?:workflows|actions)|\.circleci|\.buildkite|\.gitlab/ci)(?:/|$)", re.I
)
_DYNAMIC = re.compile(r"(?:\.[cm]?[jt]sx?|\.rb|\.py|\.rake|\.sh|\.gradle|\.kts)$", re.I)
_IMPLEMENTATION = re.compile(
    r"(?:eslint-plugin[^/]*|stylelint-plugin[^/]*|oxlint-plugin[^/]*)/(?:lib/|src/)?rules/([^/]+)"
    r"|(?:^|/)rubocop/cop/(.+?)[.]rb$|(?:^|/)(?:eslint-rules|lint-rules)/([^/]+)",
    re.I,
)
# Requiring a comment prefix avoids counting ordinary rule names as directives.
_SUPPRESSION = re.compile(
    r"(?:#|//|/\*+|<!--|--)[ \t]*(?:\*[ \t]*)?"
    r"(?P<mode>(?:eslint|oxlint|stylelint|tslint|markdownlint|swiftlint|lint|rubocop|ktlint|yamllint)"
    r"(?::|[- ]+)(?:disable|enable|todo|ignore)(?:[:\w-]*)"
    r"|@ts-(?:ignore|nocheck|expect-error)|(?:flake8:\s*)?noqa|type:[ \t]*ignore"
    r"|(?:pylint|ruff|pyright|mypy):[ \t]*(?:disable|enable|ignore|skip)"
    r"|golangci-lint|nolint|biome-ignore(?:-all)?|no(?:sonar|semgrep|sem)|gitleaks:allow"
    r"|(?:prettier|deno-lint|c8|v8|istanbul|coverage)[ -]ignore(?:[ -]\w+)?"
    r"|(?:fmt|isort|format|clang-format)[: ]+[ \t]*(?:on|off|skip)|shellcheck[ \t]+disable"
    r"|pragma:[ \t]*no cover|eslint(?![-\w])|nocov|suppresswarnings|noinspection|sorbet:[ \t]*ignore"
    r"|brakeman:[ \t]*ignore|sqlfluff:[ \t]*disable|standard:disable|CHECKSTYLE:(?:OFF|ON))\b"
    r"(?P<body>[^\r\n]*)",
    re.I,
)
_ANNOTATION = re.compile(r"(?:@Suppress(?:Warnings)?|#\[allow)\s*\(([^)\n]+)\)")
_SEVERITY = frozenset(
    ("error", "warn", "warning", "off", "disabled", "enabled", "info", "deny", "allow", "forbid")
)
_PUBLIC_ID = re.compile(r"^[a-zA-Z0-9_@.][a-zA-Z0-9_@./:+$-]{0,149}$")
_PRIVATE_ID = re.compile(
    r"(?i)(?:password|oauth|authorization:|private[_-]?key|bearer|gh[pousr]_|sk-[a-z0-9]{18,}|"
    r"[a-f0-9]{32,}|AKIA[A-Z0-9]{16}|^[^/]+@[^/]+\.)"
)


def _name(value, default):
    if not isinstance(value, str) or not _PUBLIC_ID.fullmatch(value) or _PRIVATE_ID.search(value):
        return default
    return value


def _scalar(value):
    v = value.strip(" \t\"'").lower()
    if v in _SEVERITY:
        return v
    if v in ("true", "false"):
        return v == "true"
    if re.fullmatch(r"-?\d{1,15}(?:\.\d{1,10})?%?", v):
        return float(v.rstrip("%")) if "." in v else int(v.rstrip("%"))
    return None


def family(path):
    p = path.lower()
    name = posixpath.basename(p)
    if (
        name.endswith(
            (".md", ".mdx", ".txt", ".log", ".png", ".jpg", ".svg", ".gif", ".lock", ".snap", ".map")
        )
        and name != "gemfile.lock"
    ):
        return None
    if name == "gemfile.lock":
        return "manifest"
    if name.startswith("sgconfig") or "/ast-grep/" in "/" + p:
        return "ast-grep"
    hit = _TOOL_NAME.search(p)
    if hit:
        return hit[1].lower()
    if _HOOK.search(p):
        return "hook"
    if _WORKFLOW.search(p):
        return "workflow"
    if name == ".lisa.config.json":
        return "policy"
    if name in _NATIVE:
        return "manifest"
    if (
        _CONTROL.search(name)
        or re.search(
            r"(?:^|/)(?:\.lisa/controls|quality|architecture|lint-rules|checks|configs/controls)/", p
        )
        or re.search(r"(?:^|\.)[a-z]+lint(?:rc|ignore)?(?:\.|$)", name)
    ):
        return "quality"
    return None


def candidate(path, data):
    """Lightweight prefilter for callers streaming large non-quality assets."""
    if _PRIVATE.search(path) or not data:
        return False
    if family(path):
        return True
    if not _SOURCE.search(path) or b"\x00" in data[:512]:
        return False
    return bool(_PREFILTER.search(data) or ("/scripts/" in "/" + path and _TOOL_BYTES.search(data)))


_PREFILTER = re.compile(
    rb"(?:lint[-: /]|rubocop:|noqa|ignore|suppress|sonar|istanbul|ts-expect|ts-nocheck|pyright:|pylint:|biome-|clang-format|@ts-|"
    rb"pragma:|checkstyle:|#\[allow|nocov|noinspection|semgrep|# fmt:|# isort:|shellcheck|gitleaks:allow)",
    re.I,
)
_TOOL_BYTES = re.compile(_SCRIPT.pattern.encode(), re.I)


class _Report:
    def __init__(self, path, data, tool):
        self.path = path
        self.data = data
        self.tool = tool
        self.rows = []
        self.gaps = []
        self.links = []
        self.seen = set()
        self.signatures = set()
        self.raw = self.hash = None

    def gap(self, reason, line=1):
        # One first occurrence per unresolved class and file.
        if reason not in self.seen:
            self.seen.add(reason)
            self.gaps.append(dict(path=self.path, line=line, reason=reason))

    def add(
        self, kind, key, line, raw, value=None, *, tool=None, end=None, column=None, scope=None, mode=None
    ):
        key = _name(key, kind)
        # Thousands of rules can stand on one line. It is hashed once, not once for each of them.
        if raw is not self.raw:
            self.raw, self.hash = raw, _sha(raw)
        h = self.hash
        identity = (kind, key, line, column, h, scope)
        if identity in self.signatures:
            return
        self.signatures.add(identity)
        row = dict(path=self.path, line=line, id=key, kind=kind, tool=tool or self.tool or "source", sha256=h)
        if value is not None:
            row["value"] = value
        if end and end != line:
            row["end_line"] = end
        if column:
            row["column"] = column
        if scope:
            row["scope"] = scope
        if mode:
            row["mode"] = mode
        self.rows.append(row)

    def link(self, target, line):
        if target.startswith(("./", "../")):
            self.links.append((target, line))
        elif target and not target.startswith("node:"):
            self.gap("external input requires pinned tool resolution", line)


def _directives(r, text):
    for pattern in (_SUPPRESSION, _ANNOTATION):
        if pattern is _ANNOTATION and "@Suppress" not in text and "#[allow" not in text:
            continue
        line = 1
        prev = 0
        for hit in pattern.finditer(text):
            line += text.count("\n", prev, hit.start())
            prev = hit.start()
            if pattern is _SUPPRESSION:
                mode = hit["mode"].lower()
                body = hit["body"].split(" --", 1)[0].split("*/", 1)[0].strip(' \t:=["]')
            else:
                mode, body = "suppress", hit[1]
            tool = re.split(r"[^a-z0-9]", mode.lstrip("@"))[0]
            ids = []
            if re.search("disable|enable|todo|noqa|nolint|suppress|type:|^eslint$|^ruff|^pyright", mode):
                for chunk in body.split(","):
                    token = re.split(r"[\s=]", chunk.strip(" '\"[]{}"))[0]
                    if mode == "eslint":
                        token = token.rstrip(":")
                    if _name(token, None):
                        ids.append(token)
            for name in ids or [mode.replace(" ", "-")]:
                r.add("exception", name, line, hit[0], mode=mode, tool=tool)


def _scripts(r, text):
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith(("#", "//", "*")):
            continue
        use = re.match(r"(?:-\s*)?uses:\s*['\"]?([@./\w-]+)", line)
        if use:
            r.add("inheritance", "uses", no, raw)
            r.link(use[1], no)
        for match in _SCRIPT.finditer(line):
            r.add("script", match[0].lower().replace(" ", "-"), no, raw)
        for match in _SCRIPT_BUDGET.finditer(line):
            r.add("threshold", match[1], no, raw, _scalar(match[2]))
        if re.search(
            r"(?:continue-on-error\s*:\s*true|\|\|\s*(?:true|:)|--(?:skip|no-verify)\b)", line, re.I
        ):
            r.add("exception", "nonblocking", no, raw)
        if r.tool in ("hook", "husky", "lefthook", "workflow") and re.search(
            r"(?:^|\s)(?:run:|command:|script:|exec |sh |bash |npm |npx |yarn |pnpm |bun |bundle )", line
        ):
            r.add("hook", "command", no, raw)
        for match in re.finditer(
            r"(?:minimum_coverage(?:_by_file)?|coverageThreshold|fail_under|MAX_[A-Z_]+)\s*(?:=|:)?\s*(-?\d+(?:\.\d+)?)",
            line,
        ):
            r.add("threshold", match[0].split()[0].rstrip(":="), no, raw, _scalar(match[1]))


def _ignores(r, text):
    for no, line in enumerate(text.splitlines(), 1):
        if line.strip() and not line.lstrip().startswith(("#", "//")):
            r.add("exception", "pattern", no, line, mode="include" if line.startswith("!") else "exclude")


# Quoted strings and comments are skipped atomically. Nested containers use an
# explicit stack so malformed or deeply nested source cannot overflow recursion.
_TOKEN = re.compile(
    r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`"""
    r"""|\.\.\.|=>|[A-Za-z_$][\w$-]*|-?\d+(?:\.\d+)?|[^\s]"""
)
_PLUGIN = re.compile(
    r"(?:eslint|oxlint|stylelint|plugin|rubocop|prettier|commitlint|biome|knip|ast-grep|ruff|lint-staged)",
    re.I,
)
_SECTIONS = re.compile(r"^(?:gates|pushGate|quality|controls|verification|policy|lint|settings)$", re.I)
_INHERIT = {"extends", "inherit_from", "inherit_gem", "require", "extendsconfig"}
_FILTER = {"files", "ignores", "ignorepatterns", "exclude", "include", "patterns", "overrides", "skip"}
# Every level is hashed with all it contains. No settings file comes near this.
_DEEPEST = 200
_JS_FORMAT = re.compile(r"\.(?:[cm]?[jt]sx?|jsonc?|json5)$", re.I)


def _js(r, text):
    tokens = []
    line, prev = 1, 0
    for hit in _TOKEN.finditer(text):
        v = hit[0]
        if v.startswith(("//", "/*")):
            continue
        line += text.count("\n", prev, hit.start())
        prev = hit.start()
        tokens.append((v, line, hit.start(), hit.end()))
    pairs = {}
    opens = []
    for i, (v, no, _, _) in enumerate(tokens):
        if v in ("[", "{", "("):
            opens.append(i)
            if len(opens) > _DEEPEST:
                r.gap("nested too deeply for static extraction", no)
                return
        elif v in ("]", "}", ")"):
            if opens and (tokens[opens[-1]][0], v) in (("[", "]"), ("{", "}"), ("(", ")")):
                pairs[opens.pop()] = i
            else:
                r.gap("unmatched delimiter or embedded expression", no)
    if opens:
        r.gap("unmatched delimiter or embedded expression", tokens[opens[0]][1])

    def at(i):
        return tokens[i][0] if 0 <= i < len(tokens) else ""

    def clean(i):
        return at(i).strip("\"'`")

    def bounds(i):
        stop = pairs.get(i, i)
        return tokens[stop][1], tokens[stop][3]

    target = posixpath.basename(r.path).lower()
    is_package = target in ("package.json", "composer.json")
    is_policy = target == ".lisa.config.json"
    is_exceptions = bool(_EXCEPTION.search(target))
    is_budget = "threshold" in target
    fields = {}
    stack = []
    for i, (v, no, start, stop) in enumerate(tokens):
        while stack and stack[-1][0] <= i:
            stack.pop()
        if i in pairs:
            field = fields.get(i, "")
            if not field and i > 1 and at(i - 1) == "=":
                field = clean(i - 2)
            stack.append((pairs[i], field, i))
            continue
        name = clean(i)
        lower = name.lower()
        quoted = v.startswith(('"', "'", "`"))
        parent = stack[-1][1].lower() if stack else ""
        scope = [s[1] for s in stack[-12:] if s[1]]
        if quoted and (
            at(i - 1) in ("from", "import") or (at(i - 1) == "(" and at(i - 2) in ("require", "import"))
        ):
            if (
                _PLUGIN.search(name)
                or (name.startswith(".") and r.tool not in ("quality", "hook", "script", "workflow"))
                or r.tool == "eslint"
            ):
                is_plugin = _PLUGIN.search(name) and not name.startswith(".")
                r.add("plugin" if is_plugin else "inheritance", name, no, v)
                r.link(name, no)
            continue
        if v == "...":
            if r.tool not in ("workflow", "manifest", "quality", "hook", "script"):
                r.add(
                    "inheritance",
                    clean(i + 1),
                    no,
                    text[start : tokens[i + 1][3]] if i + 1 < len(tokens) else v,
                )
                r.gap("spread or computed policy requires runtime resolution", no)
            continue
        if i + 2 < len(tokens) and at(i + 1) == ":" and (quoted or re.match(r"^[a-zA-Z_$]", v)):
            val_idx = i + 2
            val = at(val_idx)
            end_line, end = bounds(val_idx)
            raw = text[start:end]
            if val_idx in pairs:
                fields[val_idx] = name
            if is_policy and not (_SECTIONS.match(name) or any(_SECTIONS.match(x) for x in scope)):
                continue
            if is_package and not (
                any(_PLUGIN.search(x) or _SECTIONS.match(x) for x in scope)
                or _PLUGIN.search(name)
                or parent in ("scripts", "dependencies", "devdependencies", "peerdependencies")
            ):
                continue
            first = clean(val_idx + 1) if val == "[" else clean(val_idx)
            severity = _scalar(first)
            val_simple = _scalar(val)
            ctx = {}
            if scope:
                ctx["scope"] = _sha(canonical_scope(scope, stack))[:16]
            if parent in ("devdependencies", "dependencies", "peerdependencies", "optionaldependencies"):
                if _PLUGIN.search(name):
                    r.add("plugin", name, no, raw, end=end_line)
                continue
            if parent == "scripts":
                if (
                    _SCRIPT.search(name)
                    or _SCRIPT.search(val)
                    or lower in ("precommit", "prepush", "prepare", "postinstall")
                ):
                    r.add("script", name, no, raw, end=end_line)
                continue
            if parent in ("rules", "categories", "lints", "gates") or (
                isinstance(severity, str)
                and severity in _SEVERITY
                and lower not in ("level", "severity", "kind", "mode", "type", "message", "name")
            ):
                r.add("rule", name, no, raw, severity, end=end_line, **ctx)
                if severity in ("off", "disabled", "allow") or (type(severity) is int and severity == 0):
                    r.add("exception", name, no, raw, severity, mode="disabled", end=end_line, **ctx)
                if val == "[" and at(val_idx + 2) == ",":
                    numeric = _scalar(clean(val_idx + 3))
                    if type(numeric) in (int, float):
                        r.add("threshold", name, no, raw, numeric, end=end_line, **ctx)
            elif parent in ("plugins", "jsplugins"):
                r.add("plugin", name, no, raw, end=end_line)
            elif lower in _INHERIT and val_idx not in pairs:
                r.add("inheritance", first, no, raw)
                r.link(first, no)
            elif lower in _FILTER or _EXCEPTION.search(name):
                kind = "override" if lower in ("files", "overrides", "include") else "exception"
                r.add(kind, lower, no, raw, val_simple, end=end_line, **ctx)
            elif _SECTIONS.match(name) or lower in ("enabled", "severity", "level", "strict"):
                r.add("policy", name, no, raw, val_simple, end=end_line, **ctx)
            if type(val_simple) in (int, float) and (
                is_budget or _THRESHOLD.search(name) or any(_THRESHOLD.search(x) for x in scope)
            ):
                r.add("threshold", name, no, raw, val_simple, end=end_line, **ctx)
            if is_exceptions and quoted and val in ("[", "{"):
                r.add("exception", "site", no, raw, end=end_line, **ctx)
            if lower in ("rule", "ruleid") and is_exceptions:
                r.add("exception", first, no, raw)
            continue
        if quoted and at(i - 1) in ("[", ",") and parent:
            if parent in ("plugins", "jsplugins"):
                r.add("plugin", name, no, v)
            elif parent in _INHERIT:
                r.add("inheritance", name, no, v)
                r.link(name, no)
            elif parent in _FILTER or _EXCEPTION.search(parent):
                r.add("override" if parent in ("files", "include") else "exception", "pattern", no, v)
        if is_exceptions and quoted and at(i - 1) == "[" and at(i + 1) == "," and stack:
            end_line, end = bounds(stack[-1][2])
            count = _scalar(at(i + 4)) if at(i + 3) == "," else None
            r.add("exception", "site-match", no, text[start:end], count, end=end_line)
        if at(i - 1) in ("{", ",") and at(i + 1) in (",", "}") and parent == "plugins":
            r.add("plugin", name, no, v)
        if lower in ("configs", "rules") and at(i - 1) == "." and at(i + 1) in (".", "["):
            r.add("inheritance", clean(i + 2), no, text[start : tokens[min(i + 2, len(tokens) - 1)][3]])
            r.gap("shared rule preset requires resolution", no)
        if not quoted and at(i + 1) == "=" and _THRESHOLD.search(name):
            value = _scalar(at(i + 2))
            if type(value) in (int, float):
                r.add("threshold", name, no, text[start : tokens[i + 2][3]], value)


def canonical_scope(scope, stack):
    return json.dumps([scope, [x[2] for x in stack[-12:]]], separators=(",", ":"))


def _yaml(r, text):
    """Extract declarations by indentation. Leave aliases/templates unresolved."""
    parents = []
    ruby = r.tool in ("rubocop", "reek")
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith(("#", "---", "...")):
            continue
        if re.search(r"(?:^|\s)(?:&|\*)\w|<<:|<%|\$\{\{", line):
            r.gap("YAML reference or expression requires resolution", no)
        indent = len(raw) - len(raw.lstrip())
        sequence = line.startswith("- ")
        if sequence:
            line = line[2:].strip()
        while parents and (parents[-1][0] > indent or (parents[-1][0] == indent and not sequence)):
            parents.pop()
        parent = parents[-1][1] if parents else ""
        scope = [item[1] for item in parents]
        owner = next((k for k in scope if "/" in k), "")
        if sequence and parent.lower() in ("require", "plugins", "inherit_from", "extends", "plugin"):
            ref = line.split(" #", 1)[0].strip("'\" ")
            if parent.lower() in ("plugins", "require", "plugin"):
                r.add("plugin", ref, no, raw)
            else:
                r.add("inheritance", ref, no, raw)
            if parent.lower() == "inherit_from" and not ref.startswith((".", "/")):
                ref = "./" + ref
            r.link(ref, no)
            continue
        if sequence and (parent.lower() in _FILTER or _EXCEPTION.search(parent)):
            kind = "override" if parent.lower() in ("files", "include") else "exception"
            r.add(kind, owner or "pattern", no, raw, mode=parent.lower())
            continue
        m = re.match(r"""['"]?([\w_./@$-]+)['"]?\s*:(?:\s+|$)(.*)""", line)
        if not m:
            continue
        key = m[1]
        value = m[2].split(" #", 1)[0].strip(" '\"")
        if value.startswith("#"):
            value = ""
        if not value or value[0] in ("|", ">"):
            parents.append((indent + 2 * sequence, key))
        lower = key.lower()
        scalar = _scalar(value)
        if lower == "id" and r.tool in ("ast-grep", "semgrep", "gitleaks", "quality"):
            r.add("rule", value, no, raw)
            continue
        if (
            ruby
            and not scope
            and ("/" in key or key not in ("AllCops", "inherit_mode", "plugins", "require", "inherit_from"))
        ):
            r.add("rule", key, no, raw)
        if lower in _INHERIT or lower in ("plugins", "plugin"):
            for item in value.strip("[]").split(","):
                ref = item.strip("'\" ")
                if ref:
                    r.add(
                        "plugin" if lower in ("require", "plugins", "plugin") else "inheritance", ref, no, raw
                    )
                    r.link("./" + ref if lower == "inherit_from" and not ref.startswith(".") else ref, no)
        if parent.lower() in ("rules", "gates", "linters", "detectors"):
            r.add("rule", key, no, raw, scalar)
        if lower in (
            "enabled",
            "severity",
            "enabledbydefault",
            "disabledbydefault",
            "newcops",
            "enforcedstyle",
            "language",
        ):
            r.add("policy", owner or key, no, raw, scalar, mode=lower)
            if lower == "enabled" and scalar is False or lower == "disabledbydefault" and scalar is True:
                r.add("exception", owner or key, no, raw, scalar, mode="disabled")
        if type(scalar) in (int, float) and (_THRESHOLD.search(key) or "threshold" in r.path.lower()):
            r.add("threshold", (owner + ":" if owner else "") + key, no, raw, scalar)
        if lower in _FILTER or _EXCEPTION.search(key):
            r.add(
                "override" if lower in ("files", "include") else "exception",
                owner or key,
                no,
                raw,
                mode=lower,
            )
        if value.startswith("{"):
            for pair in re.finditer(r"([a-zA-Z][\w-]*):\s*(-?\d+(?:\.\d+)?)", value):
                if _THRESHOLD.search(pair[1]):
                    r.add("threshold", pair[1], no, raw, _scalar(pair[2]))
        if r.tool in ("ast-grep", "semgrep") and lower in (
            "ruledirs",
            "utildirs",
            "testconfigs",
            "pattern",
            "fix",
            "constraints",
            "language",
        ):
            r.add("policy", lower, no, raw)


def _properties(r, text):
    section = ""
    settings = None
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith(("#", ";", "//")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line.strip("[]").lower()
            settings = None
            continue
        m = re.match(r"""['"]?([\w.\-/:]+)['"]?\s*[=:]\s*(.*)""", line)
        if m:
            key, value = m[1], m[2]
            if r.tool == "manifest" and not re.search(
                r"lint|ruff|mypy|pyright|black|isort|coverage|clippy|flake8|bandit|pylint|format",
                section + "." + key,
                re.I,
            ):
                settings = None
                continue
            settings = key
        elif settings:
            key, value = settings, line
        else:
            continue
        lower = key.lower()
        simple = _scalar(value.split("#", 1)[0].strip())
        if type(simple) in (int, float) and (_THRESHOLD.search(key) or "threshold" in section):
            r.add("threshold", key, no, raw, simple)
        elif lower in ("select", "extend-select", "enable", "ignore", "extend-ignore", "disable") or (
            "per-file-ignores" in section or "lint" in section and "rules" in section
        ):
            disabled = _EXCEPTION.search(key) or "ignore" in section
            for item in re.findall(r"['\"]?([A-Za-z][a-zA-Z0-9_./-]*)['\"]?", value.split("#", 1)[0]):
                r.add("exception" if disabled else "rule", item, no, raw)
        elif _EXCEPTION.search(key) or "exclusion" in lower:
            r.add("exception", key, no, raw)
        else:
            r.add("policy", key, no, raw, simple)
    if r.path.lower().endswith(".toml"):
        import tomllib

        try:
            tomllib.loads(text)
        except (ValueError, RecursionError):
            r.gap("invalid or unsupported TOML")


def _analyze(r):
    tool, data, path = r.tool, r.data, r.path
    name = posixpath.basename(path).lower()
    if not data:
        r.gap("empty quality input")
        return
    if len(data) > 2 * 1024 * 1024:
        r.gap("input too large for static extraction")
        return
    try:
        text = data.decode("utf-8-sig")
        if "\x00" in text:
            raise ValueError
    except ValueError:
        r.gap("non-text quality input")
        return
    _directives(r, text)
    if not tool:
        if "/scripts/" in "/" + path:
            r.tool = "script"
            _scripts(r, text)
        return
    if _LOCAL.search(path):
        r.add("override", "local", 1, data)
    match = _IMPLEMENTATION.search(path)
    if match:
        if match[2]:
            cop = "/".join("".join(part.title() for part in s.split("_")) for s in match[2].split("/"))
        else:
            cop = posixpath.splitext(match[1] or match[3])[0]
        r.add("rule", cop, 1, data, mode="implementation")
    if re.search(r"(?:eslint|oxlint|stylelint)-plugin[^/]+/(?:index\.[cm]?[jt]s|package.json)$", path):
        r.add("plugin", posixpath.basename(posixpath.dirname(path)), 1, data, mode="implementation")
    if _DYNAMIC.search(name) or name in ("gemfile", "rakefile", "makefile", ".simplecov"):
        r.gap("executable configuration is not evaluated")
    if tool in (
        "workflow",
        "hook",
        "husky",
        "lefthook",
        "manifest",
        "lintstaged",
        "lint-staged",
        "script",
        "quality",
        "simplecov",
    ) or _HOOK.search(path):
        _scripts(r, text)
    if name.endswith(("ignore", "ignore.local", "ignore.extra")) or name in (".eslintignore", ".auditignore"):
        _ignores(r, text)
    elif name.endswith((".yaml", ".yml")) or name in (".yamllint", ".reek"):
        _yaml(r, text)
    elif name.endswith((".ini", ".properties", ".conf", ".toml", ".cfg")) or name in (
        ".editorconfig",
        ".flake8",
        ".pylintrc",
        ".coveragerc",
        ".shellcheckrc",
    ):
        _properties(r, text)
    elif _JS_FORMAT.search(name) or text.lstrip().startswith(("{", "[")):
        if name.endswith(".json"):
            try:
                json.loads(text)
            except (ValueError, RecursionError):
                r.gap("nonstandard or invalid JSON")
        _js(r, text)
    elif name in (".eslintrc", ".prettierrc", ".lintstagedrc", ".stylelintrc", ".rubocop"):
        _yaml(r, text)
    elif name in ("gemfile", "gemfile.lock"):
        for no, line in enumerate(text.splitlines(), 1):
            for item in re.findall(
                r"\b(?:rubocop|reek|brakeman|standardrb|simplecov)[a-z0-9_-]*", line, re.I
            ):
                r.add("plugin", item, no, line)
    elif tool not in ("hook", "husky", "workflow"):
        r.gap("unparsed quality input")
    if not any(row["kind"] != "override" for row in r.rows):
        r.gap("no statically extractable declarations")
    if tool in ("hook", "husky", "workflow", "lefthook"):
        r.gap("actual caller and execution must be verified")


def _resolve(files, source, value):
    ref = posixpath.normpath(posixpath.join(posixpath.dirname(source), value))
    if ref.startswith("../") or ref == "..":
        return None
    stem, ext = posixpath.splitext(ref)
    if ext not in (".js", ".jsx", ".mjs", ".cjs"):
        stem = ref
    for choice in (ref, stem):
        for suffix in (
            "",
            ".ts",
            ".js",
            ".mjs",
            ".mts",
            ".cjs",
            ".json",
            ".rb",
            ".yml",
            "/index.ts",
            "/index.js",
        ):
            path = choice + suffix
            if path in files and not _PRIVATE.search(path):
                return path
    return None


def inventory(files: Mapping[str, bytes]) -> dict:
    """Return stable, source-addressable observations without executing the snapshot."""
    pending = deque()
    reports = {}
    gaps = []
    for path in sorted(files):
        if not path or path.startswith("/") or ".." in PurePosixPath(path).parts or "\x00" in path:
            gaps.append(dict(path="invalid-path-" + _sha(path)[:12], line=1, reason="unsafe input path"))
            continue
        if _PRIVATE.search(path):
            continue
        tool = family(path)
        if tool or (_SOURCE.search(path) and candidate(path, files[path])):
            pending.append((path, tool))
    while pending:
        path, tool = pending.popleft()
        if path in reports:
            continue
        r = _Report(path, files[path], tool)
        _analyze(r)
        if not tool and not r.rows and not r.gaps:
            continue
        reports[path] = r
        for target, line in r.links:
            dep = _resolve(files, path, target)
            if dep:
                pending.append((dep, family(dep) or tool))
            else:
                r.gap("unresolved local input", line)
    rows = []
    manifest = {}
    for path, r in sorted(reports.items()):
        manifest[path] = _sha(r.data)
        gaps.extend(r.gaps)
        rows.extend(sorted(r.rows, key=lambda row: (row["line"], row["kind"], row["id"], row["sha256"])))
    return dict(
        schema=1,
        files=manifest,
        rules=rows,
        gaps=gaps,
        summary=dict(
            files=len(manifest),
            rules=len(rows),
            gaps=len(gaps),
            by_kind=dict(sorted(Counter(x["kind"] for x in rows).items())),
            by_tool=dict(sorted(Counter(x["tool"] for x in rows).items())),
        ),
    )
