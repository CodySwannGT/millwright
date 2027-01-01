//! `engine/quality_inventory.py`: static quality inventory over a caller-supplied snapshot.
//!
//! Inputs are untrusted bytes. No imports from the snapshot, interpreter, config evaluation,
//! filesystem, VCS, network or package resolver. Helpers only (no operations): `ops_lisa.rs`,
//! `quality_git.rs`, `readiness_inventory.rs`, `enroll_inventory.rs`, `knowledge.rs` and
//! `embedded_context.rs` use `inventory`, `PRIVATE` and `SOURCE`.

use crate::py;
use crate::pylib::json::{self as pyjson, Options};
use crate::pylib::re::Regex;
use crate::pylib::{path as posixpath, text, toml};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::sync::LazyLock;

fn sha(data: &[u8]) -> String {
    mw_core::sha256_hex(data)
}

pub static PRIVATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"(^|/)(?:\.git|\.env(?:[.].*)?|\.npmrc|\.netrc|\.sentryclirc|\.pypirc|\.aws|id_rsa|",
        r"credentials(?:\.\w+)?|secrets?\.(?:ya?ml|json)|[^/]+\.(?:pem|der|pfx|key|p12|jks))(/|$)"
    ))
});
pub static SOURCE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"\.(?:[cm]?[jt]sx?|[jct]s|vue|svelte|astro|rb|rake|erb|pyi?|rs|sql|go|swift|scala|java|kt[s]?|",
        r"sh|bash|zsh|c|cc|cpp|h|cs|php|m|css|scss|sass|html|less|mdx|exs?|dart|ya?ml|graphql|lua|",
        r"tf|jsonc?|toml|xml|gradle|groovy)$"
    ))
});
// Names describe tool families and discovery points, not a policy or list of allowed checks.
const TOOLS: &[&str] = &[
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
];

/// `re.escape` for the tool names (letters, digits, `_` and `-`).
fn escape(name: &str) -> String {
    name.replace('-', r"\-")
}

static TOOL_NAME: LazyLock<Regex> = LazyLock::new(|| {
    let mut names: Vec<&str> = TOOLS.to_vec();
    // `sorted(_TOOLS, key=len, reverse=True)` is stable: ties keep their order.
    names.sort_by_key(|n| std::cmp::Reverse(n.len()));
    let alternation: Vec<String> = names.iter().map(|n| escape(n)).collect();
    Regex::icase(&format!(
        r"(?:^|[./_-])({})(?:rc|ignore)?(?=[./_-]|$)",
        alternation.join("|")
    ))
});
const NATIVE: &[&str] = &[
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
];
static CONTROL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"(?:^|[./_-])(?:lint(?:er|ing|ers|rc)?|lint[-_.]staged|style[-_.]?(?:check|rules?)|code[-_.]?(?:style|quality)|",
        r"quality|check(?:s)?|ratchet|thresholds?|guardrails?|gates?|policy|policies|controls?|guard|",
        r"architecture|boundaries|forbidden|suppressions?|waivers?|exceptions?|conformance|",
        r"required-checks?|coverage|mutation|format(?:ter)?|ruleset|static[-_.]analysis)(?:[./_-]|$)"
    ))
});
static LOCAL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(r"(?:^|[./_-])(?:local|override[s]?|overlay[s]?|custom|extra)(?:$|[./_-])")
});
static EXCEPTION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"(?:exception|waiver|suppress|ignore|exclude|allowlist|denylist|whitelist|blacklist|",
        r"skipp?ed|exempt|baseline|_todo\.|disable|allowed(?:methods|patterns))"
    ))
});
static THRESHOLD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"(?:^max|^min(?:imum)?(?:[_A-Z-]|$)|threshold|budget|complexity|limit|tolerance|floor|",
        r"warnings|coverage|branches|statements|functions|lines|depth|length|severity|count|score|percent)"
    ))
});
const SCRIPT_PATTERN: &str = concat!(
    r"(?<!\w)(?:lint(?:-staged)?|oxlint|eslint|stylelint|prettier|biome|rubocop|",
    r"reek|brakeman|ast-grep|sg\s+scan|knip|tsc|typecheck|type-check|yamllint|shellcheck|",
    r"actionlint|gitleaks|sonar(?:cloud|scanner)?|checkstyle|commitlint|coverage|mutation|",
    r"ruff|clippy|golangci-lint|flake8|mypy|pylint|swiftlint|semgrep|format|",
    r"quality|ratchet|architecture|static-analysis)(?!\w)"
);
static SCRIPT: LazyLock<Regex> = LazyLock::new(|| Regex::icase(SCRIPT_PATTERN));
static SCRIPT_BUDGET: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"--((?:max|min|fail|coverage|threshold|warnings)[a-zA-Z0-9-]*)[= ]+(-?\d+(?:\.\d+)?)",
    )
});
pub static HOOK: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(r"(?:^|/)(?:\.husky|\.githooks|git-hooks|\.lefthook|hooks|lefthook[^/]*)(?:/|$)")
});
pub static WORKFLOW: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r"(?:^|/)(?:\.github/(?:workflows|actions)|\.circleci|\.buildkite|\.gitlab/ci)(?:/|$)",
    )
});
static DYNAMIC: LazyLock<Regex> =
    LazyLock::new(|| Regex::icase(r"(?:\.[cm]?[jt]sx?|\.rb|\.py|\.rake|\.sh|\.gradle|\.kts)$"));
static IMPLEMENTATION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"(?:eslint-plugin[^/]*|stylelint-plugin[^/]*|oxlint-plugin[^/]*)/(?:lib/|src/)?rules/([^/]+)",
        r"|(?:^|/)rubocop/cop/(.+?)[.]rb$|(?:^|/)(?:eslint-rules|lint-rules)/([^/]+)"
    ))
});
// Requiring a comment prefix avoids counting ordinary rule names as directives.
static SUPPRESSION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"(?:#|//|/\*+|<!--|--)[ \t]*(?:\*[ \t]*)?",
        r"(?P<mode>(?:eslint|oxlint|stylelint|tslint|markdownlint|swiftlint|lint|rubocop|ktlint|yamllint)",
        r"(?::|[- ]+)(?:disable|enable|todo|ignore)(?:[:\w-]*)",
        r"|@ts-(?:ignore|nocheck|expect-error)|(?:flake8:\s*)?noqa|type:[ \t]*ignore",
        r"|(?:pylint|ruff|pyright|mypy):[ \t]*(?:disable|enable|ignore|skip)",
        r"|golangci-lint|nolint|biome-ignore(?:-all)?|no(?:sonar|semgrep|sem)|gitleaks:allow",
        r"|(?:prettier|deno-lint|c8|v8|istanbul|coverage)[ -]ignore(?:[ -]\w+)?",
        r"|(?:fmt|isort|format|clang-format)[: ]+[ \t]*(?:on|off|skip)|shellcheck[ \t]+disable",
        r"|pragma:[ \t]*no cover|eslint(?![-\w])|nocov|suppresswarnings|noinspection|sorbet:[ \t]*ignore",
        r"|brakeman:[ \t]*ignore|sqlfluff:[ \t]*disable|standard:disable|CHECKSTYLE:(?:OFF|ON))\b",
        r"(?P<body>[^\r\n]*)"
    ))
});
static ANNOTATION: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:@Suppress(?:Warnings)?|#\[allow)\s*\(([^)\n]+)\)"));
const SEVERITY: &[&str] = &[
    "error", "warn", "warning", "off", "disabled", "enabled", "info", "deny", "allow", "forbid",
];
static PUBLIC_ID: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-zA-Z0-9_@.][a-zA-Z0-9_@./:+$-]{0,149}$"));
static PRIVATE_ID: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)(?:password|oauth|authorization:|private[_-]?key|bearer|gh[pousr]_|sk-[a-z0-9]{18,}|",
        r"[a-f0-9]{32,}|AKIA[A-Z0-9]{16}|^[^/]+@[^/]+\.)"
    ))
});
static SCALAR: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"-?\d{1,15}(?:\.\d{1,10})?%?"));
static QUALITY_DIR: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?:^|/)(?:\.lisa/controls|quality|architecture|lint-rules|checks|configs/controls)/",
    )
});
static LINT_NAME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:^|\.)[a-z]+lint(?:rc|ignore)?(?:\.|$)"));
static PREFILTER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::bytes(
        concat!(
            r"(?:lint[-: /]|rubocop:|noqa|ignore|suppress|sonar|istanbul|ts-expect|ts-nocheck|pyright:|pylint:|biome-|clang-format|@ts-|",
            r"pragma:|checkstyle:|#\[allow|nocov|noinspection|semgrep|# fmt:|# isort:|shellcheck|gitleaks:allow)"
        ),
        true,
    )
});
static TOOL_BYTES: LazyLock<Regex> = LazyLock::new(|| Regex::bytes(SCRIPT_PATTERN, true));
static NOT_TOOL_CHAR: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^a-z0-9]"));
static ID_MODE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"disable|enable|todo|noqa|nolint|suppress|type:|^eslint$|^ruff|^pyright")
});
static ID_END: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\s=]"));
static USES: LazyLock<Regex> = LazyLock::new(|| Regex::new(r#"(?:-\s*)?uses:\s*['"]?([@./\w-]+)"#));
static NONBLOCKING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(r"(?:continue-on-error\s*:\s*true|\|\|\s*(?:true|:)|--(?:skip|no-verify)\b)")
});
static HOOK_COMMAND: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?:^|\s)(?:run:|command:|script:|exec |sh |bash |npm |npx |yarn |pnpm |bun |bundle )",
    )
});
static NAMED_THRESHOLD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?:minimum_coverage(?:_by_file)?|coverageThreshold|fail_under|MAX_[A-Z_]+)\s*(?:=|:)?\s*(-?\d+(?:\.\d+)?)",
    )
});
// Quoted strings and comments are skipped atomically. Nested containers use an
// explicit stack so malformed or deeply nested source cannot overflow recursion.
static TOKEN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r#"//[^\n]*|/\*[\s\S]*?\*/|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`"#,
        r"|\.\.\.|=>|[A-Za-z_$][\w$-]*|-?\d+(?:\.\d+)?|[^\s]"
    ))
});
static PLUGIN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r"(?:eslint|oxlint|stylelint|plugin|rubocop|prettier|commitlint|biome|knip|ast-grep|ruff|lint-staged)",
    )
});
static SECTIONS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(r"^(?:gates|pushGate|quality|controls|verification|policy|lint|settings)$")
});
const INHERIT: &[&str] = &[
    "extends",
    "inherit_from",
    "inherit_gem",
    "require",
    "extendsconfig",
];
const FILTER: &[&str] = &[
    "files",
    "ignores",
    "ignorepatterns",
    "exclude",
    "include",
    "patterns",
    "overrides",
    "skip",
];
static JS_FORMAT: LazyLock<Regex> =
    LazyLock::new(|| Regex::icase(r"\.(?:[cm]?[jt]sx?|jsonc?|json5)$"));
static IDENT_START: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[a-zA-Z_$]"));
static YAML_REFERENCE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:^|\s)(?:&|\*)\w|<<:|<%|\$\{\{"));
static YAML_KEY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"['"]?([\w_./@$-]+)['"]?\s*:(?:\s+|$)(.*)"#));
static YAML_PAIR: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"([a-zA-Z][\w-]*):\s*(-?\d+(?:\.\d+)?)"));
static PROPERTY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"['"]?([\w.\-/:]+)['"]?\s*[=:]\s*(.*)"#));
static MANIFEST_TOOL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(r"lint|ruff|mypy|pyright|black|isort|coverage|clippy|flake8|bandit|pylint|format")
});
static PROPERTY_ITEM: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"['"]?([A-Za-z][a-zA-Z0-9_./-]*)['"]?"#));
static PLUGIN_PACKAGE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:eslint|oxlint|stylelint)-plugin[^/]+/(?:index\.[cm]?[jt]s|package.json)$")
});
static GEM: LazyLock<Regex> =
    LazyLock::new(|| Regex::icase(r"\b(?:rubocop|reek|brakeman|standardrb|simplecov)[a-z0-9_-]*"));

/// `_name`: a public rule identifier, or the default.
fn name<'a>(value: &'a str, default: Option<&'a str>) -> Option<&'a str> {
    if PUBLIC_ID.fullmatch(value).is_none() || PRIVATE_ID.is_match(value) {
        return default;
    }
    Some(value)
}

/// `_scalar`: a severity word, a boolean, a number, or `None`.
fn scalar(value: &str) -> Value {
    let v = text::lower(text::strip_chars(value, " \t\"'"));
    if SEVERITY.contains(&v.as_str()) {
        return json!(v);
    }
    if v == "true" || v == "false" {
        return json!(v == "true");
    }
    if SCALAR.fullmatch(&v).is_some() {
        // `int()` and `float()` read any Unicode decimal digit.
        let ascii: String = text::rstrip_chars(&v, "%")
            .chars()
            .map(|c| match text::digit(c) {
                Some(d) => char::from(b'0' + d as u8),
                None => c,
            })
            .collect();
        return if v.contains('.') {
            ascii.parse::<f64>().map_or(Value::Null, |f| json!(f))
        } else {
            ascii.parse::<i64>().map_or(Value::Null, |i| json!(i))
        };
    }
    Value::Null
}

fn is_number(v: &Value) -> bool {
    v.is_number()
}

/// `family(path)`: the tool family a path belongs to, if any.
pub fn family(path: &str) -> Option<String> {
    let p = text::lower(path);
    let name = posixpath::basename(&p);
    let skipped = [
        ".md", ".mdx", ".txt", ".log", ".png", ".jpg", ".svg", ".gif", ".lock", ".snap", ".map",
    ];
    if skipped.iter().any(|e| name.ends_with(e)) && name != "gemfile.lock" {
        return None;
    }
    if name == "gemfile.lock" {
        return Some("manifest".into());
    }
    if name.starts_with("sgconfig") || format!("/{p}").contains("/ast-grep/") {
        return Some("ast-grep".into());
    }
    if let Some(hit) = TOOL_NAME.search(&p) {
        return Some(text::lower(hit.get(1)));
    }
    if HOOK.is_match(&p) {
        return Some("hook".into());
    }
    if WORKFLOW.is_match(&p) {
        return Some("workflow".into());
    }
    if name == ".lisa.config.json" {
        return Some("policy".into());
    }
    if NATIVE.contains(&name) {
        return Some("manifest".into());
    }
    if CONTROL.is_match(name) || QUALITY_DIR.is_match(&p) || LINT_NAME.is_match(name) {
        return Some("quality".into());
    }
    None
}

/// `candidate(path, data)`: lightweight prefilter for callers streaming large non-quality assets.
pub fn candidate(path: &str, data: &[u8]) -> bool {
    if PRIVATE.is_match(path) || data.is_empty() {
        return false;
    }
    if family(path).is_some() {
        return true;
    }
    if !SOURCE.is_match(path) || data[..data.len().min(512)].contains(&0) {
        return false;
    }
    PREFILTER.search_bytes(data)
        || (format!("/{path}").contains("/scripts/") && TOOL_BYTES.search_bytes(data))
}

type Identity = (String, String, usize, String, Option<String>);

struct Report<'d> {
    path: String,
    data: &'d [u8],
    tool: Option<String>,
    rows: Vec<Value>,
    gaps: Vec<Value>,
    links: Vec<(String, usize)>,
    seen: HashSet<String>,
    signatures: HashSet<Identity>,
}

/// Keyword arguments of `_Report.add`.
#[derive(Default)]
struct Extra<'a> {
    tool: Option<&'a str>,
    end: Option<usize>,
    scope: Option<String>,
    mode: Option<&'a str>,
}

impl Report<'_> {
    fn gap(&mut self, reason: &str, line: usize) {
        // One first occurrence per unresolved class and file.
        if self.seen.insert(reason.to_string()) {
            self.gaps
                .push(json!({"path": self.path, "line": line, "reason": reason}));
        }
    }

    fn add(&mut self, kind: &str, key: &str, line: usize, raw: &[u8], value: Value, x: Extra) {
        let key = name(key, Some(kind)).unwrap_or(kind).to_string();
        let h = sha(raw);
        let identity = (
            kind.to_string(),
            key.clone(),
            line,
            h.clone(),
            x.scope.clone(),
        );
        if !self.signatures.insert(identity) {
            return;
        }
        let tool = [x.tool, self.tool.as_deref()]
            .into_iter()
            .flatten()
            .find(|t| !t.is_empty())
            .unwrap_or("source");
        let mut row = json!({
            "path": self.path, "line": line, "id": key, "kind": kind, "tool": tool, "sha256": h,
        });
        if !value.is_null() {
            row["value"] = value;
        }
        if let Some(end) = x.end.filter(|&e| e != 0 && e != line) {
            row["end_line"] = json!(end);
        }
        if let Some(scope) = x.scope.filter(|s| !s.is_empty()) {
            row["scope"] = json!(scope);
        }
        if let Some(mode) = x.mode.filter(|m| !m.is_empty()) {
            row["mode"] = json!(mode);
        }
        self.rows.push(row);
    }

    fn put(&mut self, kind: &str, key: &str, line: usize, raw: &str) {
        self.add(
            kind,
            key,
            line,
            raw.as_bytes(),
            Value::Null,
            Extra::default(),
        );
    }

    fn link(&mut self, target: &str, line: usize) {
        if target.starts_with("./") || target.starts_with("../") {
            self.links.push((target.to_string(), line));
        } else if !target.is_empty() && !target.starts_with("node:") {
            self.gap("external input requires pinned tool resolution", line);
        }
    }

    fn tool_is(&self, names: &[&str]) -> bool {
        self.tool.as_deref().is_some_and(|t| names.contains(&t))
    }
}

/// `_directives`: comment directives that switch checks off, and suppression annotations.
fn directives(r: &mut Report, src: &str) {
    for annotation in [false, true] {
        if annotation && !src.contains("@Suppress") && !src.contains("#[allow") {
            continue;
        }
        let pattern = if annotation {
            &ANNOTATION
        } else {
            &SUPPRESSION
        };
        let (mut line, mut prev) = (1, 0);
        for hit in pattern.finditer(src) {
            line += text::count(&src[prev..hit.start()], "\n");
            prev = hit.start();
            let (mode, body) = if annotation {
                ("suppress".to_string(), hit.get(1).to_string())
            } else {
                let body = text::before(text::before(hit.name("body").unwrap_or(""), " --"), "*/");
                (
                    text::lower(hit.name("mode").unwrap_or("")),
                    text::strip_chars(body, " \t:=[\"]").to_string(),
                )
            };
            let tool = NOT_TOOL_CHAR
                .split_first(text::lstrip_chars(&mode, "@"))
                .to_string();
            let mut ids: Vec<String> = Vec::new();
            if ID_MODE.is_match(&mode) {
                for chunk in body.split(',') {
                    let mut token = ID_END.split_first(text::strip_chars(chunk, " '\"[]{}"));
                    if mode == "eslint" {
                        token = text::rstrip_chars(token, ":");
                    }
                    if name(token, None).is_some() {
                        ids.push(token.to_string());
                    }
                }
            }
            if ids.is_empty() {
                ids.push(mode.replace(' ', "-"));
            }
            for id in ids {
                r.add(
                    "exception",
                    &id,
                    line,
                    hit.as_str().as_bytes(),
                    Value::Null,
                    Extra {
                        mode: Some(&mode),
                        tool: Some(&tool),
                        ..Extra::default()
                    },
                );
            }
        }
    }
}

/// `_scripts`: commands, budgets and non-blocking steps in scripts, hooks and workflows.
fn scripts(r: &mut Report, src: &str) {
    for (index, raw) in text::splitlines(src).into_iter().enumerate() {
        let no = index + 1;
        let line = text::strip(raw);
        if line.is_empty()
            || line.starts_with('#')
            || line.starts_with("//")
            || line.starts_with('*')
        {
            continue;
        }
        if let Some(uses) = USES.match_(line) {
            r.put("inheritance", "uses", no, raw);
            r.link(uses.get(1), no);
        }
        for m in SCRIPT.finditer(line) {
            r.put(
                "script",
                &text::lower(m.as_str()).replace(' ', "-"),
                no,
                raw,
            );
        }
        for m in SCRIPT_BUDGET.finditer(line) {
            r.add(
                "threshold",
                m.get(1),
                no,
                raw.as_bytes(),
                scalar(m.get(2)),
                Extra::default(),
            );
        }
        if NONBLOCKING.is_match(line) {
            r.put("exception", "nonblocking", no, raw);
        }
        if r.tool_is(&["hook", "husky", "lefthook", "workflow"]) && HOOK_COMMAND.is_match(line) {
            r.put("hook", "command", no, raw);
        }
        for m in NAMED_THRESHOLD.finditer(line) {
            let key = text::rstrip_chars(text::split(m.as_str())[0], ":=");
            r.add(
                "threshold",
                key,
                no,
                raw.as_bytes(),
                scalar(m.get(1)),
                Extra::default(),
            );
        }
    }
}

/// `_ignores`: one exception per pattern line.
fn ignores(r: &mut Report, src: &str) {
    for (index, line) in text::splitlines(src).into_iter().enumerate() {
        let trimmed = text::lstrip(line);
        if !text::strip(line).is_empty() && !trimmed.starts_with('#') && !trimmed.starts_with("//")
        {
            let mode = if line.starts_with('!') {
                "include"
            } else {
                "exclude"
            };
            r.add(
                "exception",
                "pattern",
                index + 1,
                line.as_bytes(),
                Value::Null,
                Extra {
                    mode: Some(mode),
                    ..Extra::default()
                },
            );
        }
    }
}

/// `canonical_scope`: the nesting a rule was declared under.
pub fn canonical_scope(scope: &[String], opens: &[usize]) -> String {
    py::dumps(
        &json!([scope, opens]),
        &py::Dumps {
            compact: true,
            ..py::Dumps::default()
        },
    )
}

fn quoted_token(v: &str) -> bool {
    v.starts_with('"') || v.starts_with('\'') || v.starts_with('`')
}

/// `_js`: declarations in JSON and JavaScript-like configuration, by token.
fn js(r: &mut Report, src: &str) {
    let mut tokens: Vec<(&str, usize, usize, usize)> = Vec::new();
    let (mut line, mut prev) = (1, 0);
    for hit in TOKEN.finditer(src) {
        let v = hit.as_str();
        if v.starts_with("//") || v.starts_with("/*") {
            continue;
        }
        line += text::count(&src[prev..hit.start()], "\n");
        prev = hit.start();
        tokens.push((v, line, hit.start(), hit.end()));
    }
    const DEEPEST: usize = 200;
    let mut pairs: HashMap<usize, usize> = HashMap::new();
    let mut opens: Vec<usize> = Vec::new();
    for (i, &(v, no, _, _)) in tokens.iter().enumerate() {
        if matches!(v, "[" | "{" | "(") {
            opens.push(i);
            // `_DEEPEST`: every level is hashed with all it contains. No settings file comes near.
            if opens.len() > DEEPEST {
                r.gap("nested too deeply for static extraction", no);
                return;
            }
        } else if matches!(v, "]" | "}" | ")") {
            let matched = opens
                .last()
                .is_some_and(|&o| matches!((tokens[o].0, v), ("[", "]") | ("{", "}") | ("(", ")")));
            if matched {
                let o = opens.pop().unwrap_or_default();
                pairs.insert(o, i);
            } else {
                r.gap("unmatched delimiter or embedded expression", no);
            }
        }
    }
    if let Some(&first) = opens.first() {
        r.gap(
            "unmatched delimiter or embedded expression",
            tokens[first].1,
        );
    }
    let at = |i: i64| -> &str {
        if i >= 0 && (i as usize) < tokens.len() {
            tokens[i as usize].0
        } else {
            ""
        }
    };
    let clean = |i: i64| -> &str { text::strip_chars(at(i), "\"'`") };
    let bounds = |i: usize| -> (usize, usize) {
        let stop = *pairs.get(&i).unwrap_or(&i);
        (tokens[stop].1, tokens[stop].3)
    };
    let target = text::lower(posixpath::basename(&r.path));
    let is_package = target == "package.json" || target == "composer.json";
    let is_policy = target == ".lisa.config.json";
    let is_exceptions = EXCEPTION.is_match(&target);
    let is_budget = target.contains("threshold");
    let mut fields: HashMap<usize, String> = HashMap::new();
    let mut stack: Vec<(usize, String, usize)> = Vec::new();
    let n = tokens.len();
    for (iu, &(v, no, start, _)) in tokens.iter().enumerate() {
        let i = iu as i64;
        while stack.last().is_some_and(|s| s.0 <= iu) {
            stack.pop();
        }
        if let Some(&close) = pairs.get(&iu) {
            let mut field = fields.get(&iu).cloned().unwrap_or_default();
            if field.is_empty() && iu > 1 && at(i - 1) == "=" {
                field = clean(i - 2).to_string();
            }
            stack.push((close, field, iu));
            continue;
        }
        let name_ = clean(i);
        let lower = text::lower(name_);
        let quoted = quoted_token(v);
        let parent = stack.last().map(|s| text::lower(&s.1)).unwrap_or_default();
        let tail = &stack[stack.len().saturating_sub(12)..];
        let scope: Vec<String> = tail
            .iter()
            .filter(|s| !s.1.is_empty())
            .map(|s| s.1.clone())
            .collect();
        if quoted
            && (matches!(at(i - 1), "from" | "import")
                || (at(i - 1) == "(" && matches!(at(i - 2), "require" | "import")))
        {
            if PLUGIN.is_match(name_)
                || (name_.starts_with('.')
                    && !r.tool_is(&["quality", "hook", "script", "workflow"]))
                || r.tool_is(&["eslint"])
            {
                let is_plugin = PLUGIN.is_match(name_) && !name_.starts_with('.');
                r.put(
                    if is_plugin { "plugin" } else { "inheritance" },
                    name_,
                    no,
                    v,
                );
                r.link(name_, no);
            }
            continue;
        }
        if v == "..." {
            if !r.tool_is(&["workflow", "manifest", "quality", "hook", "script"]) {
                let raw = if iu + 1 < n {
                    &src[start..tokens[iu + 1].3]
                } else {
                    v
                };
                r.put("inheritance", clean(i + 1), no, raw);
                r.gap("spread or computed policy requires runtime resolution", no);
            }
            continue;
        }
        if iu + 2 < n && at(i + 1) == ":" && (quoted || IDENT_START.match_(v).is_some()) {
            let val_idx = iu + 2;
            let val = at(val_idx as i64);
            let (end_line, end) = bounds(val_idx);
            let raw = &src[start..end];
            if pairs.contains_key(&val_idx) {
                fields.insert(val_idx, name_.to_string());
            }
            if is_policy
                && !(SECTIONS.is_match(name_) || scope.iter().any(|x| SECTIONS.is_match(x)))
            {
                continue;
            }
            if is_package
                && !(scope
                    .iter()
                    .any(|x| PLUGIN.is_match(x) || SECTIONS.is_match(x))
                    || PLUGIN.is_match(name_)
                    || matches!(
                        parent.as_str(),
                        "scripts" | "dependencies" | "devdependencies" | "peerdependencies"
                    ))
            {
                continue;
            }
            let first = if val == "[" {
                clean(val_idx as i64 + 1)
            } else {
                clean(val_idx as i64)
            };
            let severity = scalar(first);
            let val_simple = scalar(val);
            let ctx = if scope.is_empty() {
                None
            } else {
                let opens: Vec<usize> = tail.iter().map(|x| x.2).collect();
                Some(py::slice(
                    &sha(canonical_scope(&scope, &opens).as_bytes()),
                    None,
                    Some(16),
                ))
            };
            let with_end = |scope: Option<String>| Extra {
                end: Some(end_line),
                scope,
                ..Extra::default()
            };
            if matches!(
                parent.as_str(),
                "devdependencies" | "dependencies" | "peerdependencies" | "optionaldependencies"
            ) {
                if PLUGIN.is_match(name_) {
                    r.add(
                        "plugin",
                        name_,
                        no,
                        raw.as_bytes(),
                        Value::Null,
                        with_end(None),
                    );
                }
                continue;
            }
            if parent == "scripts" {
                if SCRIPT.is_match(name_)
                    || SCRIPT.is_match(val)
                    || matches!(
                        lower.as_str(),
                        "precommit" | "prepush" | "prepare" | "postinstall"
                    )
                {
                    r.add(
                        "script",
                        name_,
                        no,
                        raw.as_bytes(),
                        Value::Null,
                        with_end(None),
                    );
                }
                continue;
            }
            let severity_word = severity.as_str().is_some_and(|s| SEVERITY.contains(&s));
            if matches!(parent.as_str(), "rules" | "categories" | "lints" | "gates")
                || (severity_word
                    && !matches!(
                        lower.as_str(),
                        "level" | "severity" | "kind" | "mode" | "type" | "message" | "name"
                    ))
            {
                r.add(
                    "rule",
                    name_,
                    no,
                    raw.as_bytes(),
                    severity.clone(),
                    with_end(ctx.clone()),
                );
                let off = matches!(severity.as_str(), Some("off" | "disabled" | "allow"))
                    || severity.as_i64() == Some(0) && severity.is_i64();
                if off {
                    r.add(
                        "exception",
                        name_,
                        no,
                        raw.as_bytes(),
                        severity.clone(),
                        Extra {
                            mode: Some("disabled"),
                            end: Some(end_line),
                            scope: ctx.clone(),
                            ..Extra::default()
                        },
                    );
                }
                if val == "[" && at(val_idx as i64 + 2) == "," {
                    let numeric = scalar(clean(val_idx as i64 + 3));
                    if is_number(&numeric) {
                        r.add(
                            "threshold",
                            name_,
                            no,
                            raw.as_bytes(),
                            numeric,
                            with_end(ctx.clone()),
                        );
                    }
                }
            } else if matches!(parent.as_str(), "plugins" | "jsplugins") {
                r.add(
                    "plugin",
                    name_,
                    no,
                    raw.as_bytes(),
                    Value::Null,
                    with_end(None),
                );
            } else if INHERIT.contains(&lower.as_str()) && !pairs.contains_key(&val_idx) {
                r.put("inheritance", first, no, raw);
                r.link(first, no);
            } else if FILTER.contains(&lower.as_str()) || EXCEPTION.is_match(name_) {
                let kind = if matches!(lower.as_str(), "files" | "overrides" | "include") {
                    "override"
                } else {
                    "exception"
                };
                r.add(
                    kind,
                    &lower,
                    no,
                    raw.as_bytes(),
                    val_simple.clone(),
                    with_end(ctx.clone()),
                );
            } else if SECTIONS.is_match(name_)
                || matches!(lower.as_str(), "enabled" | "severity" | "level" | "strict")
            {
                r.add(
                    "policy",
                    name_,
                    no,
                    raw.as_bytes(),
                    val_simple.clone(),
                    with_end(ctx.clone()),
                );
            }
            if is_number(&val_simple)
                && (is_budget
                    || THRESHOLD.is_match(name_)
                    || scope.iter().any(|x| THRESHOLD.is_match(x)))
            {
                r.add(
                    "threshold",
                    name_,
                    no,
                    raw.as_bytes(),
                    val_simple.clone(),
                    with_end(ctx.clone()),
                );
            }
            if is_exceptions && quoted && matches!(val, "[" | "{") {
                r.add(
                    "exception",
                    "site",
                    no,
                    raw.as_bytes(),
                    Value::Null,
                    with_end(ctx.clone()),
                );
            }
            if matches!(lower.as_str(), "rule" | "ruleid") && is_exceptions {
                r.put("exception", first, no, raw);
            }
            continue;
        }
        if quoted && matches!(at(i - 1), "[" | ",") && !parent.is_empty() {
            if matches!(parent.as_str(), "plugins" | "jsplugins") {
                r.put("plugin", name_, no, v);
            } else if INHERIT.contains(&parent.as_str()) {
                r.put("inheritance", name_, no, v);
                r.link(name_, no);
            } else if FILTER.contains(&parent.as_str()) || EXCEPTION.is_match(&parent) {
                let kind = if matches!(parent.as_str(), "files" | "include") {
                    "override"
                } else {
                    "exception"
                };
                r.put(kind, "pattern", no, v);
            }
        }
        if is_exceptions
            && quoted
            && at(i - 1) == "["
            && at(i + 1) == ","
            && let Some(top) = stack.last()
        {
            let (end_line, end) = bounds(top.2);
            let count = if at(i + 3) == "," {
                scalar(at(i + 4))
            } else {
                Value::Null
            };
            r.add(
                "exception",
                "site-match",
                no,
                &src.as_bytes()[start..end],
                count,
                Extra {
                    end: Some(end_line),
                    ..Extra::default()
                },
            );
        }
        if matches!(at(i - 1), "{" | ",") && matches!(at(i + 1), "," | "}") && parent == "plugins" {
            r.put("plugin", name_, no, v);
        }
        if matches!(lower.as_str(), "configs" | "rules")
            && at(i - 1) == "."
            && matches!(at(i + 1), "." | "[")
        {
            let last = tokens[(iu + 2).min(n - 1)].3;
            r.put("inheritance", clean(i + 2), no, &src[start..last]);
            r.gap("shared rule preset requires resolution", no);
        }
        if !quoted && at(i + 1) == "=" && THRESHOLD.is_match(name_) {
            let value = scalar(at(i + 2));
            if is_number(&value) {
                let raw = &src[start..tokens[iu + 2].3];
                r.add(
                    "threshold",
                    name_,
                    no,
                    raw.as_bytes(),
                    value,
                    Extra::default(),
                );
            }
        }
    }
}

/// `_yaml`: declarations by indentation. Aliases and templates stay unresolved.
fn yaml(r: &mut Report, src: &str) {
    let mut parents: Vec<(usize, String)> = Vec::new();
    let ruby = r.tool_is(&["rubocop", "reek"]);
    for (index, raw) in text::splitlines(src).into_iter().enumerate() {
        let no = index + 1;
        let mut line = text::strip(raw);
        if line.is_empty()
            || line.starts_with('#')
            || line.starts_with("---")
            || line.starts_with("...")
        {
            continue;
        }
        if YAML_REFERENCE.is_match(line) {
            r.gap("YAML reference or expression requires resolution", no);
        }
        let indent = py::len(raw) - py::len(text::lstrip(raw));
        let sequence = line.starts_with("- ");
        if sequence {
            line = text::strip(&line[2..]);
        }
        while parents
            .last()
            .is_some_and(|p| p.0 > indent || (p.0 == indent && !sequence))
        {
            parents.pop();
        }
        let parent = parents.last().map(|p| p.1.clone()).unwrap_or_default();
        let parent_lower = text::lower(&parent);
        let scope: Vec<String> = parents.iter().map(|p| p.1.clone()).collect();
        let owner = scope
            .iter()
            .find(|k| k.contains('/'))
            .cloned()
            .unwrap_or_default();
        if sequence
            && matches!(
                parent_lower.as_str(),
                "require" | "plugins" | "inherit_from" | "extends" | "plugin"
            )
        {
            let mut reference = text::strip_chars(text::before(line, " #"), "'\" ").to_string();
            if matches!(parent_lower.as_str(), "plugins" | "require" | "plugin") {
                r.put("plugin", &reference, no, raw);
            } else {
                r.put("inheritance", &reference, no, raw);
            }
            if parent_lower == "inherit_from"
                && !(reference.starts_with('.') || reference.starts_with('/'))
            {
                reference = format!("./{reference}");
            }
            r.link(&reference, no);
            continue;
        }
        if sequence && (FILTER.contains(&parent_lower.as_str()) || EXCEPTION.is_match(&parent)) {
            let kind = if matches!(parent_lower.as_str(), "files" | "include") {
                "override"
            } else {
                "exception"
            };
            let key = if owner.is_empty() { "pattern" } else { &owner };
            r.add(
                kind,
                key,
                no,
                raw.as_bytes(),
                Value::Null,
                Extra {
                    mode: Some(&parent_lower),
                    ..Extra::default()
                },
            );
            continue;
        }
        let Some(m) = YAML_KEY.match_(line) else {
            continue;
        };
        let key = m.get(1).to_string();
        let mut value = text::strip_chars(text::before(m.get(2), " #"), " '\"");
        if value.starts_with('#') {
            value = "";
        }
        if value.is_empty() || value.starts_with('|') || value.starts_with('>') {
            parents.push((indent + 2 * usize::from(sequence), key.clone()));
        }
        let lower = text::lower(&key);
        let simple = scalar(value);
        let owner_or_key = if owner.is_empty() {
            key.clone()
        } else {
            owner.clone()
        };
        if lower == "id" && r.tool_is(&["ast-grep", "semgrep", "gitleaks", "quality"]) {
            r.put("rule", value, no, raw);
            continue;
        }
        if ruby
            && scope.is_empty()
            && (key.contains('/')
                || !matches!(
                    key.as_str(),
                    "AllCops" | "inherit_mode" | "plugins" | "require" | "inherit_from"
                ))
        {
            r.put("rule", &key, no, raw);
        }
        if INHERIT.contains(&lower.as_str()) || matches!(lower.as_str(), "plugins" | "plugin") {
            for item in text::strip_chars(value, "[]").split(',') {
                let reference = text::strip_chars(item, "'\" ");
                if !reference.is_empty() {
                    let kind = if matches!(lower.as_str(), "require" | "plugins" | "plugin") {
                        "plugin"
                    } else {
                        "inheritance"
                    };
                    r.put(kind, reference, no, raw);
                    if lower == "inherit_from" && !reference.starts_with('.') {
                        r.link(&format!("./{reference}"), no);
                    } else {
                        r.link(reference, no);
                    }
                }
            }
        }
        if matches!(
            parent_lower.as_str(),
            "rules" | "gates" | "linters" | "detectors"
        ) {
            r.add(
                "rule",
                &key,
                no,
                raw.as_bytes(),
                simple.clone(),
                Extra::default(),
            );
        }
        if matches!(
            lower.as_str(),
            "enabled"
                | "severity"
                | "enabledbydefault"
                | "disabledbydefault"
                | "newcops"
                | "enforcedstyle"
                | "language"
        ) {
            let mode = Extra {
                mode: Some(&lower),
                ..Extra::default()
            };
            r.add(
                "policy",
                &owner_or_key,
                no,
                raw.as_bytes(),
                simple.clone(),
                mode,
            );
            if (lower == "enabled" && simple == json!(false))
                || (lower == "disabledbydefault" && simple == json!(true))
            {
                let mode = Extra {
                    mode: Some("disabled"),
                    ..Extra::default()
                };
                r.add(
                    "exception",
                    &owner_or_key,
                    no,
                    raw.as_bytes(),
                    simple.clone(),
                    mode,
                );
            }
        }
        if is_number(&simple)
            && (THRESHOLD.is_match(&key) || text::lower(&r.path).contains("threshold"))
        {
            let id = if owner.is_empty() {
                key.clone()
            } else {
                format!("{owner}:{key}")
            };
            r.add(
                "threshold",
                &id,
                no,
                raw.as_bytes(),
                simple.clone(),
                Extra::default(),
            );
        }
        if FILTER.contains(&lower.as_str()) || EXCEPTION.is_match(&key) {
            let kind = if matches!(lower.as_str(), "files" | "include") {
                "override"
            } else {
                "exception"
            };
            let mode = Extra {
                mode: Some(&lower),
                ..Extra::default()
            };
            r.add(kind, &owner_or_key, no, raw.as_bytes(), Value::Null, mode);
        }
        if value.starts_with('{') {
            for pair in YAML_PAIR.finditer(value) {
                if THRESHOLD.is_match(pair.get(1)) {
                    r.add(
                        "threshold",
                        pair.get(1),
                        no,
                        raw.as_bytes(),
                        scalar(pair.get(2)),
                        Extra::default(),
                    );
                }
            }
        }
        if r.tool_is(&["ast-grep", "semgrep"])
            && matches!(
                lower.as_str(),
                "ruledirs"
                    | "utildirs"
                    | "testconfigs"
                    | "pattern"
                    | "fix"
                    | "constraints"
                    | "language"
            )
        {
            r.put("policy", &lower, no, raw);
        }
    }
}

/// `_properties`: INI, properties and TOML settings by section.
fn properties(r: &mut Report, src: &str) {
    let mut section = String::new();
    let mut settings: Option<String> = None;
    for (index, raw) in text::splitlines(src).into_iter().enumerate() {
        let no = index + 1;
        let line = text::strip(raw);
        if line.is_empty()
            || line.starts_with('#')
            || line.starts_with(';')
            || line.starts_with("//")
        {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            section = text::lower(text::strip_chars(line, "[]"));
            settings = None;
            continue;
        }
        let (key, value) = if let Some(m) = PROPERTY.match_(line) {
            let (key, value) = (m.get(1).to_string(), m.get(2).to_string());
            if r.tool_is(&["manifest"]) && !MANIFEST_TOOL.is_match(&format!("{section}.{key}")) {
                settings = None;
                continue;
            }
            settings = Some(key.clone());
            (key, value)
        } else if let Some(key) = &settings {
            (key.clone(), line.to_string())
        } else {
            continue;
        };
        let lower = text::lower(&key);
        let uncommented = text::before(&value, "#");
        let simple = scalar(text::strip(uncommented));
        if is_number(&simple) && (THRESHOLD.is_match(&key) || section.contains("threshold")) {
            r.add(
                "threshold",
                &key,
                no,
                raw.as_bytes(),
                simple,
                Extra::default(),
            );
        } else if matches!(
            lower.as_str(),
            "select" | "extend-select" | "enable" | "ignore" | "extend-ignore" | "disable"
        ) || (section.contains("per-file-ignores")
            || section.contains("lint") && section.contains("rules"))
        {
            let disabled = EXCEPTION.is_match(&key) || section.contains("ignore");
            for item in PROPERTY_ITEM.findall(uncommented) {
                r.put(if disabled { "exception" } else { "rule" }, item, no, raw);
            }
        } else if EXCEPTION.is_match(&key) || lower.contains("exclusion") {
            r.put("exception", &key, no, raw);
        } else {
            r.add("policy", &key, no, raw.as_bytes(), simple, Extra::default());
        }
    }
    if text::lower(&r.path).ends_with(".toml") && !toml::valid(src) {
        r.gap("invalid or unsupported TOML", 1);
    }
}

/// `_analyze`: extract one file's declarations by its family and format.
fn analyze(r: &mut Report) {
    let tool = r.tool.clone();
    let data = r.data;
    let path = r.path.clone();
    let name = text::lower(posixpath::basename(&path));
    if data.is_empty() {
        r.gap("empty quality input", 1);
        return;
    }
    if data.len() > 2 * 1024 * 1024 {
        r.gap("input too large for static extraction", 1);
        return;
    }
    let body = data.strip_prefix(b"\xef\xbb\xbf").unwrap_or(data);
    let src = match std::str::from_utf8(body) {
        Ok(s) if !s.contains('\0') => s,
        _ => {
            r.gap("non-text quality input", 1);
            return;
        }
    };
    directives(r, src);
    let Some(tool) = tool.filter(|t| !t.is_empty()) else {
        if format!("/{path}").contains("/scripts/") {
            r.tool = Some("script".into());
            scripts(r, src);
        }
        return;
    };
    if LOCAL.is_match(&path) {
        r.add("override", "local", 1, data, Value::Null, Extra::default());
    }
    if let Some(m) = IMPLEMENTATION.search(&path) {
        let cop = if let Some(cop) = m.group(2).filter(|s| !s.is_empty()) {
            cop.split('/')
                .map(|s| s.split('_').map(text::title).collect::<String>())
                .collect::<Vec<_>>()
                .join("/")
        } else {
            let file = m.group(1).filter(|s| !s.is_empty()).unwrap_or(m.get(3));
            posixpath::splitext(file).0.to_string()
        };
        let mode = Extra {
            mode: Some("implementation"),
            ..Extra::default()
        };
        r.add("rule", &cop, 1, data, Value::Null, mode);
    }
    if PLUGIN_PACKAGE.is_match(&path) {
        let package = posixpath::basename(posixpath::dirname(&path)).to_string();
        let mode = Extra {
            mode: Some("implementation"),
            ..Extra::default()
        };
        r.add("plugin", &package, 1, data, Value::Null, mode);
    }
    if DYNAMIC.is_match(&name)
        || matches!(
            name.as_str(),
            "gemfile" | "rakefile" | "makefile" | ".simplecov"
        )
    {
        r.gap("executable configuration is not evaluated", 1);
    }
    if matches!(
        tool.as_str(),
        "workflow"
            | "hook"
            | "husky"
            | "lefthook"
            | "manifest"
            | "lintstaged"
            | "lint-staged"
            | "script"
            | "quality"
            | "simplecov"
    ) || HOOK.is_match(&path)
    {
        scripts(r, src);
    }
    let ends = |suffixes: &[&str]| suffixes.iter().any(|s| name.ends_with(s));
    if ends(&["ignore", "ignore.local", "ignore.extra"])
        || matches!(name.as_str(), ".eslintignore" | ".auditignore")
    {
        ignores(r, src);
    } else if ends(&[".yaml", ".yml"]) || matches!(name.as_str(), ".yamllint" | ".reek") {
        yaml(r, src);
    } else if ends(&[".ini", ".properties", ".conf", ".toml", ".cfg"])
        || matches!(
            name.as_str(),
            ".editorconfig" | ".flake8" | ".pylintrc" | ".coveragerc" | ".shellcheckrc"
        )
    {
        properties(r, src);
    } else if JS_FORMAT.is_match(&name) || {
        let s = text::lstrip(src);
        s.starts_with('{') || s.starts_with('[')
    } {
        if name.ends_with(".json") && pyjson::loads(src, Options::default()).is_err() {
            r.gap("nonstandard or invalid JSON", 1);
        }
        js(r, src);
    } else if matches!(
        name.as_str(),
        ".eslintrc" | ".prettierrc" | ".lintstagedrc" | ".stylelintrc" | ".rubocop"
    ) {
        yaml(r, src);
    } else if matches!(name.as_str(), "gemfile" | "gemfile.lock") {
        for (index, line) in text::splitlines(src).into_iter().enumerate() {
            for item in GEM.finditer(line) {
                r.put("plugin", item.as_str(), index + 1, line);
            }
        }
    } else if !matches!(tool.as_str(), "hook" | "husky" | "workflow") {
        r.gap("unparsed quality input", 1);
    }
    if !r.rows.iter().any(|row| row["kind"] != json!("override")) {
        r.gap("no statically extractable declarations", 1);
    }
    if matches!(tool.as_str(), "hook" | "husky" | "workflow" | "lefthook") {
        r.gap("actual caller and execution must be verified", 1);
    }
}

/// `_resolve`: a relative reference to another file of the snapshot.
fn resolve(files: &BTreeMap<String, Vec<u8>>, source: &str, value: &str) -> Option<String> {
    let reference = posixpath::normpath(&posixpath::join(posixpath::dirname(source), value));
    if reference.starts_with("../") || reference == ".." {
        return None;
    }
    let (stem, ext) = posixpath::splitext(&reference);
    let stem = if matches!(ext, ".js" | ".jsx" | ".mjs" | ".cjs") {
        stem
    } else {
        &reference
    };
    for choice in [reference.as_str(), stem] {
        for suffix in [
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
        ] {
            let path = format!("{choice}{suffix}");
            if files.contains_key(&path) && !PRIVATE.is_match(&path) {
                return Some(path);
            }
        }
    }
    None
}

fn counter(rows: &[Value], key: &str) -> Value {
    let mut counts: BTreeMap<String, usize> = BTreeMap::new();
    for row in rows {
        *counts
            .entry(row[key].as_str().unwrap_or_default().to_string())
            .or_default() += 1;
    }
    json!(counts)
}

/// `inventory(files)`: stable, source-addressable observations without executing the snapshot.
pub fn inventory(files: &BTreeMap<String, Vec<u8>>) -> Value {
    let mut pending: VecDeque<(String, Option<String>)> = VecDeque::new();
    let mut reports: BTreeMap<String, Report> = BTreeMap::new();
    let mut gaps: Vec<Value> = Vec::new();
    for (path, data) in files {
        let parent = path.split('/').any(|part| part == "..");
        if path.is_empty() || path.starts_with('/') || parent || path.contains('\0') {
            let id = format!(
                "invalid-path-{}",
                py::slice(&sha(path.as_bytes()), None, Some(12))
            );
            gaps.push(json!({"path": id, "line": 1, "reason": "unsafe input path"}));
            continue;
        }
        if PRIVATE.is_match(path) {
            continue;
        }
        let tool = family(path);
        if tool.is_some() || (SOURCE.is_match(path) && candidate(path, data)) {
            pending.push_back((path.clone(), tool));
        }
    }
    while let Some((path, tool)) = pending.pop_front() {
        if reports.contains_key(&path) {
            continue;
        }
        let mut r = Report {
            path: path.clone(),
            data: &files[&path],
            tool: tool.clone(),
            rows: Vec::new(),
            gaps: Vec::new(),
            links: Vec::new(),
            seen: HashSet::new(),
            signatures: HashSet::new(),
        };
        analyze(&mut r);
        if tool.is_none() && r.rows.is_empty() && r.gaps.is_empty() {
            continue;
        }
        for (target, line) in r.links.clone() {
            match resolve(files, &path, &target) {
                Some(dep) => {
                    let next = family(&dep).or_else(|| tool.clone());
                    pending.push_back((dep, next));
                }
                None => r.gap("unresolved local input", line),
            }
        }
        reports.insert(path, r);
    }
    let mut rows: Vec<Value> = Vec::new();
    let mut manifest = Map::new();
    for (path, r) in reports {
        manifest.insert(path, json!(sha(r.data)));
        gaps.extend(r.gaps);
        let mut mine = r.rows;
        py::sort_by_key(&mut mine, |row| {
            json!([row["line"], row["kind"], row["id"], row["sha256"]])
        });
        rows.extend(mine);
    }
    let summary = json!({
        "files": manifest.len(),
        "rules": rows.len(),
        "gaps": gaps.len(),
        "by_kind": counter(&rows, "kind"),
        "by_tool": counter(&rows, "tool"),
    });
    json!({"schema": 1, "files": manifest, "rules": rows, "gaps": gaps, "summary": summary})
}

#[cfg(test)]
mod tests {
    use super::*;

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
            .collect()
    }

    /// Vectors recorded from the Python module by `vectors/generate.py`: a synthetic repository,
    /// each of its files alone, and seeded mutations of it.
    #[test]
    fn matches_python_vectors() {
        let cases: Value =
            serde_json::from_str(include_str!("../../vectors/quality_inventory.json")).unwrap();
        let mut failed = Vec::new();
        for case in cases.as_array().unwrap() {
            let files: BTreeMap<String, Vec<u8>> = case["files"]
                .as_object()
                .unwrap()
                .iter()
                .map(|(k, v)| (k.clone(), unhex(v.as_str().unwrap())))
                .collect();
            let got = inventory(&files);
            if mw_core::canonical(&got).unwrap() != mw_core::canonical(&case["expected"]).unwrap() {
                failed.push(case["name"].as_str().unwrap().to_string());
            }
        }
        assert!(failed.is_empty(), "{} differ: {failed:?}", failed.len());
    }
}
