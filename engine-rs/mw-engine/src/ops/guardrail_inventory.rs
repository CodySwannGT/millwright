//! `engine/guardrail_inventory.py`: bounded observations of properties, collected alongside the
//! existing quality inventory. Helper-only: `knowledge.index` calls `capture` and `changes`;
//! `guardrails` and `guardrail_answers` read `TOOLS`, `LIMIT`, `SCHEMA`, `parser` and `hints`.
//!
//! These are leads for an agent. A tool name missing from this list proves nothing. Never run
//! project code or export commands, matched text, arguments or rule settings. The source index
//! establishes declarations only. Verification belongs to the controller.
//!
//! Not reproduced: Python's `RecursionError` from `json.loads` on a `package.json` nested tens of
//! thousands deep (see `pylib::json::loads`); such a file reads as JSON here.

use super::{quality_inventory as inventory, quality_native, quality_packs};
use crate::py;
use crate::pylib::json::{self as pyjson, J, Options};
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashMap};
use std::path::Path;
use std::sync::LazyLock;

pub const SCHEMA: i64 = 1;
pub const LIMIT: usize = 6;

/// `TOOLS`: several tools observe several properties. The rule or threshold can be more specific
/// than its tool. Neither a tool name nor a workflow establishes authority.
pub const TOOLS: &[(&str, &str)] = &[
    (
        "style",
        "lint eslint oxlint stylelint rubocop biome ruff flake8 pylint clippy swiftlint golangci-lint checkstyle",
    ),
    (
        "format",
        "format prettier black rustfmt clang-format swiftformat dprint editorconfig oxfmt",
    ),
    (
        "types",
        "tsc tsconfig typecheck type-check mypy pyright phpstan psalm sorbet",
    ),
    ("build", "build compile"),
    (
        "structure",
        "architecture dependency-cruiser madge complexity max-depth max-lines max-params boundaries",
    ),
    (
        "unused",
        concat!(
            "knip depcheck no-unused-vars unused-imports no-unused-modules vulture deadcode periphery ",
            "machete cargo-machete udeps cargo-udeps dead_code unused"
        ),
    ),
    ("tests", "test pytest unittest rspec jest vitest"),
    ("effectiveness", "mutant stryker mutation mutmut"),
    (
        "coverage",
        "codecov nycrc c8rc coveragerc simplecov coverage vitest-coverage",
    ),
    ("credentials", "gitleaks gitguardian"),
    (
        "dependencies",
        "audit pip-audit cargo-audit dependabot renovate",
    ),
    (
        "static_analysis",
        "static-analysis semgrep sonar sonarscanner sonarcloud bandit brakeman checkov shellcheck actionlint",
    ),
    ("traceability", "commitlint commitizen"),
    // A comment linter shows that a comment exists, never that it is true or useful.
    (
        "comments",
        "jsdoc eslint-plugin-jsdoc interrogate pydocstyle yard rubocop-yard",
    ),
    ("journeys", "playwright cypress maestro webdriverio"),
    ("accessibility", "axe axe-core pa11y jsx-a11y"),
    ("performance", "lighthouse k6 locust artillery autocannon"),
    ("ratchet", "ratchet"),
    ("recovery", "rollback restore-drill"),
    ("monitoring", "alertmanager prometheus datadog"),
    ("external_review", ""),
    ("custom", ""),
];

/// `_BY_NAME`: a later property wins a name listed twice, as Python's dict comprehension.
static BY_NAME: LazyLock<HashMap<&'static str, &'static str>> = LazyLock::new(|| {
    let mut m = HashMap::new();
    for (prop, names) in TOOLS {
        for name in py::split(names) {
            m.insert(name, *prop);
        }
    }
    m
});

/// `_SETS`: a variable with its value.
const SETS: &str = r#"\w+=(?:"[^"]*"|'[^']*'|[^\s;&|"'(`]*)(?=[\s;&|]|$)"#;
static SETS_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(SETS));
/// `_PIECE`: a command in its pieces: a variable with its value, what ends the command, any other
/// word.
static PIECE: LazyLock<Regex> = LazyLock::new(|| Regex::new(&format!(r"{SETS}|[;&|]|[^\s;&|]+")));
static NAME: LazyLock<Regex> =
    LazyLock::new(|| Regex::icase(r"(?:[.\w/-]+/)?([a-z0-9][\w.-]*)(?![\w.=-])"));
static NO_USE: LazyLock<Regex> = LazyLock::new(|| Regex::icase(r"(?:install|init|--version)\b"));
/// `_STARTERS`: programs that start another one.
const STARTERS: &[&str] = &[
    "npm", "pnpm", "yarn", "bun", "npx", "make", "cargo", "uvx", "exec",
];
/// `_STARTS_WITH`: starters that do it only with one of these words.
const STARTS_WITH: &[(&str, &[&str])] = &[
    ("uv", &["run"]),
    ("poetry", &["run"]),
    ("pipx", &["run"]),
    ("swift", &["run"]),
    ("mint", &["run"]),
    ("bundle", &["exec"]),
    ("go", &["run", "tool"]),
];
/// `_VALUED`: options of a starter that have a value of their own.
static VALUED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"--?(?:with(?:-editable|-requirements)?|python(?:-platform)?|(?:no-|only-)?(?:group|extra)|package|dir|directory|project|filter(?:-prod)?",
        r"|workspace|env-file|prefix|cwd|tags|config(?:-file|-setting)?|manifest-path|target(?:-dir)?|features|(?:default-)?index|(?:extra-)?index-url",
        r"|find-links|registry|userconfig|cache-(?:dir|folder)|loglevel|reporter|p|C|f)"
    ))
});
/// `_ONLY_WITH`: the name of a server program as well. Only this use of it is the tool.
const ONLY_WITH: &[(&str, &str)] = &[("periphery", "scan")];
static ALLOWED: LazyLock<Regex> = LazyLock::new(|| Regex::new(r#"\blevel\s*=\s*["']allow["']"#));
static PYTHON: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"python[.0-9]*"));
static NOT_MODULE: LazyLock<Regex> = LazyLock::new(|| Regex::icase(r"-[a-z]*[a-ln-z]"));
static MODULE: LazyLock<Regex> = LazyLock::new(|| Regex::icase(r"-[a-z]*m"));

/// `_past(words, at, starter)`: past the options of a starter, and past the values that belong to
/// them.
fn past(words: &[&str], mut at: usize, starter: &str) -> usize {
    while at < words.len() && words[at].starts_with('-') {
        let valued =
            VALUED.fullmatch(words[at]).is_some() || (starter == "npm" && words[at] == "-w");
        at += if valued && at + 1 < words.len() && !words[at + 1].starts_with('-') {
            2
        } else {
            1
        };
    }
    at
}

/// `_program(words)`: the program that one command starts, without its variables and starters.
fn program(words: &[&str]) -> Option<String> {
    let mut at = 0;
    while at < words.len() && SETS_RE.fullmatch(words[at]).is_some() {
        at += 1;
    }
    while at < words.len() {
        let word = text::lower(words[at]);
        let after = past(words, at + 1, &word);
        let then = if after < words.len() {
            text::lower(words[after])
        } else {
            String::new()
        };
        if let Some((_, with)) = STARTS_WITH.iter().find(|(w, _)| *w == word) {
            if !with.contains(&then.as_str()) {
                break;
            }
            at = past(words, after + 1, &word);
            // A program of the project itself is no tool, whatever it is called: go run ./cmd/audit.
            if (word.as_str(), then.as_str()) == ("go", "run")
                && at < words.len()
                && words[at].starts_with('.')
            {
                return None;
            }
        } else if STARTERS.contains(&word.as_str()) {
            let more = if ["npm", "pnpm", "yarn", "bun"].contains(&word.as_str()) {
                then == "run"
            } else {
                word == "cargo" && then.starts_with('+')
            };
            at = if more {
                past(words, after + 1, &word)
            } else {
                after
            };
        } else if PYTHON.fullmatch(&word).is_some() {
            let mut module = at + 1;
            while module < words.len() && NOT_MODULE.fullmatch(words[module]).is_some() {
                module += 1;
            }
            if module == words.len() || MODULE.fullmatch(words[module]).is_none() {
                break;
            }
            at = module + 1;
        } else {
            break;
        }
    }
    let found = if at < words.len() {
        NAME.match_(words[at])
    } else {
        None
    };
    let found = found?;
    if at + 1 < words.len() && NO_USE.match_(words[at + 1]).is_some() {
        return None;
    }
    let name = text::lower(found.get(1));
    match ONLY_WITH.iter().find(|(n, _)| *n == name) {
        None => Some(name),
        Some((_, needs)) => words[at + 1..]
            .iter()
            .any(|w| text::lower(text::strip_chars(w, "\"'()")) == *needs)
            .then_some(name),
    }
}

/// `_programs(command)`.
fn programs(command: &str) -> BTreeSet<String> {
    let mut words: Vec<&str> = Vec::new();
    let mut found = BTreeSet::new();
    let pieces = PIECE.finditer(command);
    for piece in pieces.iter().map(|m| m.as_str()).chain([";"]) {
        if !matches!(piece, ";" | "&" | "|") {
            words.push(piece);
        } else {
            found.extend(program(&words));
            words.clear();
        }
    }
    found
}

static FLOOR: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?<![\w-])--cov-fail-under(?:=|\s+)(\d{1,6}(?:\.\d{1,6})?)(?=\s|$|['"])"#)
});
static RUN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^\s*(?:-\s*)?(?:run|script|command|uses):\s*(.*)"));
static THRESHOLD: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r"(?:coverage|fail[_-]under|cov-fail-under|^(?:branches|functions|statements|lines)$)",
    )
});
static TEST: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?:^|/)(?:tests?/|spec/|__tests__/|test_[^/]+\.py$)|[._](?:test|spec)\.[^/]+$|_test\.go$",
    )
});
static OR_TRUE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\|\|\s*(?:true|:)"));

/// `_HINTS`: consequence hints only, never a project classification or a permission.
const HINTS: &[(&str, &str)] = &[
    (
        "money",
        r"payments?|payroll|billing|refunds?|checkout|invoices?|charges?|transactions?",
    ),
    (
        "identity",
        r"auth(?:entication|orization)?|logins?|sessions?|identity|permissions?",
    ),
    (
        "personal_data",
        r"personal.data|pii|patient|contacts?|inquir(?:y|ies)|profiles?",
    ),
    ("public", r"public|routes?|endpoints?|webhooks?|visitors?"),
    ("storage", r"migrations?|backups?|restore|storage|schemas?"),
];
static WORDS: LazyLock<Vec<(&'static str, Regex)>> = LazyLock::new(|| {
    HINTS
        .iter()
        .map(|(k, v)| {
            let pattern = format!("(?:^|[^a-z0-9])(?:{v})(?=$|[^a-z0-9])");
            (*k, Regex::icase(&pattern))
        })
        .collect()
});

/// `hints(text)`, sorted.
pub fn hints(text: &str) -> BTreeSet<String> {
    WORDS
        .iter()
        .filter(|(_, pattern)| pattern.is_match(text))
        .map(|(k, _)| (*k).to_string())
        .collect()
}

fn stage(path: &str) -> &'static str {
    if inventory::WORKFLOW.is_match(path)
        || path.ends_with(".gitlab-ci.yml")
        || path.ends_with("Jenkinsfile")
    {
        return "workflow";
    }
    if inventory::HOOK.is_match(path) {
        return if path.contains("pre-push") {
            "push"
        } else if path.contains("commit") {
            "commit"
        } else {
            "hook"
        };
    }
    "repository"
}

fn text_of(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("AttributeError"))
}

/// `_properties(row, allowed)`.
/// `allowed` is the manifest's set of lines that switch a rule off, `None` for the empty tuple
/// another file gets.
fn properties(row: &Value, allowed: Option<&[i64]>) -> Result<BTreeSet<&'static str>, Error> {
    let key = text::lower(text_of(py::at(row, "id")?)?);
    let kind = py::at(row, "kind")?;
    if py::eq(kind, &json!("threshold")) && THRESHOLD.is_match(&key) {
        return Ok(BTreeSet::from(["coverage"]));
    }
    // To a linter it means switched off. In a list of what a project checks it can mean the
    // opposite.
    if !py::eq(py::at(row, "tool")?, &json!("quality")) {
        let off = row.get("value").is_some_and(|v| py::eq(v, &json!("allow"))) || {
            let line = py::at(row, "line")?;
            if allowed.is_some() {
                py::hashable(line)?;
            }
            allowed
                .unwrap_or_default()
                .iter()
                .any(|n| py::eq(line, &json!(n)))
        };
        if off {
            return Ok(BTreeSet::new());
        }
    }
    let last = key.rsplit('/').next().unwrap_or(&key).to_string();
    let first = key.split('/').next().unwrap_or(&key).to_string();
    let mut ids = vec![key.clone(), last, first];
    if ["rule", "threshold", "policy"]
        .iter()
        .any(|k| py::eq(kind, &json!(k)))
    {
        ids.push(text::lower(text_of(py::at(row, "tool")?)?));
    }
    Ok(ids
        .iter()
        .filter_map(|k| BY_NAME.get(k.as_str()).copied())
        .collect())
}

/// `parser()`: an index from an older parser is a request to refresh, never current evidence.
pub fn parser(root: &Path) -> Result<String, Error> {
    let mut parts = Vec::new();
    for name in [
        "guardrail_inventory.py",
        "quality_inventory.py",
        "quality_native.py",
        "quality_packs.py",
    ] {
        let bytes = std::fs::read(root.join("engine").join(name)).map_err(|e| py::os_error(&e))?;
        parts.push(json!(sha256_hex(&bytes)));
    }
    digest(&Value::Array(parts)).map_err(|_| Error::raised("ValueError"))
}

/// `_config(path)`: a declaration in a control file, not an example or an implementation.
fn config(path: &str) -> bool {
    let Some(family) = inventory::family(path) else {
        return false;
    };
    !TEST.is_match(path)
        && (!(family == "quality" || family == "manifest")
            || [
                ".json", ".jsonc", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".xml",
            ]
            .iter()
            .any(|e| path.ends_with(e))
            || path.contains(".config."))
}

/// `_commands(path, text, stage)`: recover common literal commands only. Never interpret shell or
/// expand substitutions. Also whether Python's generator raised ValueError after these.
fn commands(path: &str, text: &str, stage: &str) -> Result<(Vec<(Value, String)>, bool), Error> {
    let mut out = Vec::new();
    if path.rsplit('/').next() == Some("package.json") {
        let Ok(package) = pyjson::loads(text, Options::default()) else {
            return Ok((out, true));
        };
        let empty = J::Dict(Vec::new());
        let scripts = match &package {
            J::Dict(_) => package.get("scripts").unwrap_or(&empty),
            _ => return Ok((out, true)),
        };
        let J::Dict(pairs) = scripts else {
            return Ok((out, true));
        };
        // `scripts.values()`: one entry per key, at its first position, with its last value.
        let mut keys: Vec<&Vec<u8>> = Vec::new();
        for (k, _) in pairs {
            if !keys.contains(&k) {
                keys.push(k);
            }
        }
        for k in keys {
            let value = pairs.iter().rev().find(|(key, _)| key == k).map(|(_, v)| v);
            match value {
                Some(J::Str(s)) => match std::str::from_utf8(s) {
                    // Script keys and descriptions do not establish what the command does.
                    Ok(command) => out.push((Value::Null, command.to_string())),
                    Err(_) => return Err(Error::new(FALLBACK, "lone surrogate in a script")),
                },
                _ => return Ok((out, true)),
            }
        }
        return Ok((out, false));
    }
    let mut block: Option<usize> = None;
    for (i, raw) in text::splitlines(text).into_iter().enumerate() {
        let no = i + 1;
        let mut line = text::strip(raw).to_string();
        if line.is_empty() || line.starts_with('#') || line.starts_with("//") {
            continue;
        }
        if stage == "workflow" {
            let indent = raw.chars().count() - text::lstrip(raw).chars().count();
            if block.is_none_or(|b| indent <= b) {
                block = None;
                let Some(m) = RUN.match_(raw) else {
                    continue;
                };
                line = text::strip(m.get(1)).to_string();
                if matches!(line.as_str(), "|" | ">" | "|-" | ">-") {
                    block = Some(
                        indent
                            + if text::lstrip(raw).starts_with('-') {
                                2
                            } else {
                                0
                            },
                    );
                    continue;
                }
            }
        } else if stage == "repository" && !raw.starts_with('\t') {
            continue;
        }
        out.push((json!(no), line));
    }
    Ok((out, false))
}

/// Counter-like maps that keep the order of first increment.
fn bump(m: &mut Map<String, Value>, key: &str) {
    let n = m.get(key).and_then(Value::as_i64).unwrap_or(0);
    m.insert(key.to_string(), json!(n + 1));
}

struct Capture<'a> {
    files: HashMap<&'a str, &'a [u8]>,
    report: &'a Value,
    evidence: Map<String, Value>,
    totals: Map<String, Value>,
    weak: Map<String, Value>,
    zero_floors: Map<String, Value>,
    tools: Vec<(String, BTreeSet<String>)>,
}

#[derive(Default)]
struct Extra {
    threshold: Option<Value>,
    setting: Value,
    zero: bool,
    nonblocking: bool,
}

impl Capture<'_> {
    fn add(
        &mut self,
        prop: &str,
        path: &str,
        line: Value,
        tool: &str,
        x: Extra,
    ) -> Result<(), Error> {
        bump(&mut self.totals, prop);
        match self.tools.iter_mut().find(|(p, _)| p == prop) {
            Some((_, names)) => {
                names.insert(tool.to_string());
            }
            None => self
                .tools
                .push((prop.to_string(), BTreeSet::from([tool.to_string()]))),
        }
        if x.zero {
            bump(&mut self.zero_floors, prop);
        }
        if x.zero || x.nonblocking {
            bump(&mut self.weak, prop);
        }
        let list = self
            .evidence
            .entry(prop.to_string())
            .or_insert_with(|| json!([]));
        let len = list.as_array().map_or(0, Vec::len);
        if len >= LIMIT && !x.zero {
            return Ok(());
        }
        let hash = |v: &Value| digest(v).map_err(|_| Error::raised("ValueError"));
        let source = py::get(py::at(self.report, "files")?, path, &Value::Null)?.clone();
        let mut item = json!({
            "stage": stage(path), "line": line, "tool": tool, "authority": "unconfirmed",
            "control": "unknown", "path_digest": hash(&json!(path))?, "source": source,
        });
        if let Some(threshold) = x.threshold {
            item["threshold"] = threshold;
            item["setting"] = json!(hash(&json!([path, x.setting, tool]))?);
        }
        if x.zero {
            item["reason"] = json!("zero_floor");
        } else if x.nonblocking {
            item["reason"] = json!("exception");
        }
        if !py::truthy(&item["source"]) {
            let data = self
                .files
                .get(path)
                .ok_or_else(|| Error::raised("KeyError"))?;
            item["source"] = json!(sha256_hex(data));
        }
        let list = self
            .evidence
            .get_mut(prop)
            .and_then(Value::as_array_mut)
            .ok_or_else(|| Error::raised("KeyError"))?;
        if x.zero {
            list.insert(0, item);
            list.truncate(LIMIT);
        } else {
            list.push(item);
        }
        Ok(())
    }

    fn floor(&mut self, path: &str, no: Value, floor: &str) -> Result<(), Error> {
        let value: f64 = floor.parse().map_err(|_| Error::raised("ValueError"))?;
        self.add(
            "coverage",
            path,
            no,
            "pytest",
            Extra {
                threshold: Some(json!(value)),
                zero: value == 0.0,
                ..Extra::default()
            },
        )
    }
}

fn number_kind(v: &Value) -> bool {
    // `type(x) in (int, float)`: bools excluded.
    matches!(v, Value::Number(_))
}

/// `capture(files, report, repository, native)`: keep bounded references for the operator and
/// count every recognized source.
pub fn capture(
    root: &Path,
    files: &[(String, Vec<u8>)],
    report: &Value,
    repository: &str,
    native: &Value,
) -> Result<Value, Error> {
    let mut cap = Capture {
        files: files
            .iter()
            .map(|(k, v)| (k.as_str(), v.as_slice()))
            .collect(),
        report,
        evidence: Map::new(),
        totals: Map::new(),
        weak: Map::new(),
        zero_floors: Map::new(),
        tools: Vec::new(),
    };
    let mut languages: BTreeSet<&str> = BTreeSet::new();
    let mut paths: BTreeSet<String> = BTreeSet::new();
    let count = |v: &Value| -> Result<usize, Error> {
        match v {
            Value::Array(a) => Ok(a.len()),
            Value::Object(m) => Ok(m.len()),
            Value::String(s) => Ok(py::len(s)),
            _ => Err(Error::raised("TypeError")),
        }
    };
    let mut unknown = count(py::at(report, "gaps")?)? + count(py::at(report, "skipped")?)?;

    let rules = py::iterate(py::at(report, "rules")?)?;
    let mut exceptions: Vec<(Value, Value)> = Vec::new();
    for r in &rules {
        if py::eq(py::at(r, "kind")?, &json!("exception")) {
            let pair = (py::at(r, "path")?.clone(), py::at(r, "line")?.clone());
            py::hashable(&pair.0)?;
            py::hashable(&pair.1)?;
            exceptions.push(pair);
        }
    }
    let excepted = |path: &Value, line: &Value| {
        exceptions
            .iter()
            .any(|(p, l)| py::eq(p, path) && py::eq(l, line))
    };
    let mut allowed: HashMap<String, Vec<i64>> = HashMap::new();
    for row in &rules {
        let kind = py::at(row, "kind")?;
        if !["rule", "threshold", "policy"]
            .iter()
            .any(|k| py::eq(kind, &json!(k)))
        {
            continue;
        }
        let path_value = py::at(row, "path")?;
        let path = path_value
            .as_str()
            .ok_or_else(|| Error::new(FALLBACK, "rule path is not text"))?;
        if !config(path) {
            continue;
        }
        let line = py::at(row, "line")?.clone();
        let mut threshold = if py::eq(kind, &json!("threshold")) {
            py::get(row, "value", &Value::Null)?.clone()
        } else {
            Value::Null
        };
        if !number_kind(&threshold) || !threshold.as_f64().is_some_and(f64::is_finite) {
            threshold = Value::Null;
        }
        let tool = text::lower(text_of(py::at(row, "tool")?)?);
        // Lines of a manifest that switch a rule off. Each file is read once, however many rules
        // it has.
        if py::eq(py::at(row, "tool")?, &json!("manifest")) && !allowed.contains_key(path) {
            let raw = cap
                .files
                .get(path)
                .ok_or_else(|| Error::raised("KeyError"))?;
            let body = String::from_utf8_lossy(raw);
            let lines: Vec<i64> = text::splitlines(&body)
                .iter()
                .enumerate()
                .filter(|(_, line)| ALLOWED.is_match(line))
                .map(|(i, _)| i as i64 + 1)
                .collect();
            allowed.insert(path.to_string(), lines);
        }
        let mut props: Vec<&str> = properties(row, allowed.get(path).map(Vec::as_slice))?
            .into_iter()
            .collect();
        if props.is_empty() {
            props.push("custom");
        }
        let nonblocking = excepted(path_value, &line);
        for prop in props {
            let named = if BY_NAME.contains_key(tool.as_str()) {
                tool.as_str()
            } else {
                "declaration"
            };
            let zero = prop == "coverage" && threshold.as_f64() == Some(0.0);
            cap.add(
                prop,
                path,
                line.clone(),
                named,
                Extra {
                    threshold: (!threshold.is_null()).then(|| threshold.clone()),
                    setting: py::at(row, "id")?.clone(),
                    zero,
                    nonblocking,
                },
            )?;
        }
    }

    // Inventory already knows lint and threshold syntax. Count partial reads.
    let empty = json!({});
    let native = if py::truthy(native) { native } else { &empty };
    let Value::Object(adapters_in) = native else {
        return Err(Error::raised("AttributeError"));
    };
    let mut adapters: Vec<(String, Value)> = Vec::new();
    for spec in adapters_in.values() {
        let key = digest(spec).map_err(|_| Error::raised("ValueError"))?;
        match adapters.iter_mut().find(|(k, _)| *k == key) {
            Some(slot) => slot.1 = spec.clone(),
            None => adapters.push((key, spec.clone())),
        }
    }
    let mut applicable: BTreeSet<String> = BTreeSet::new();
    let mut budget: usize = 2 * 1024 * 1024;
    let mut sorted: Vec<&(String, Vec<u8>)> = files.iter().collect();
    sorted.sort_by(|a, b| a.0.cmp(&b.0));
    for (path, raw) in sorted {
        let path = path.as_str();
        if inventory::PRIVATE.is_match(path) {
            continue;
        }
        let qualified = json!(format!("{repository}/{path}"));
        for (selector, spec) in &adapters {
            if !applicable.contains(selector) && quality_native::matches(spec, &qualified)? {
                applicable.insert(selector.clone());
            }
        }
        for (pack, _) in quality_packs::PACKS {
            if quality_packs::matches(pack, path) {
                languages.insert(pack);
            }
        }
        if !(path.starts_with("docs/")
            || path.starts_with("vendor/")
            || path.starts_with("node_modules/"))
        {
            paths.extend(hints(path));
        }
        if TEST.is_match(path) && inventory::SOURCE.is_match(path) {
            cap.add("tests", path, json!(1), "test_source", Extra::default())?;
        }
        let stage = stage(path);
        let filename = path.rsplit('/').next().unwrap_or(path);
        let is_config = matches!(
            filename,
            "pytest.ini" | "tox.ini" | "setup.cfg" | "pyproject.toml"
        );
        if stage == "repository" && !is_config && !matches!(filename, "Makefile" | "package.json") {
            continue;
        }
        if raw.len() > budget.min(256 * 1024) {
            unknown += 1;
            continue;
        }
        budget -= raw.len();
        let Ok(text) = std::str::from_utf8(raw) else {
            unknown += 1;
            continue;
        };
        if is_config {
            for (i, line) in text::splitlines(text).into_iter().enumerate() {
                let stripped = text::strip(line);
                if stripped.starts_with("addopts") || stripped.starts_with("--") {
                    for floor in FLOOR.findall(line) {
                        cap.floor(path, json!(i + 1), floor)?;
                    }
                }
            }
            continue;
        }
        let (found_commands, raised) = commands(path, text, stage)?;
        for (no, command) in found_commands {
            if py::len(&command) > 4096 {
                unknown += 1;
                continue;
            }
            let stripped = text::strip_chars(&command, " @-'\"");
            let found: BTreeSet<String> = programs(stripped)
                .into_iter()
                .filter(|name| BY_NAME.contains_key(name.as_str()))
                .collect();
            let nonblocking = excepted(&json!(path), &no) || OR_TRUE.is_match(&command);
            for name in &found {
                let prop = BY_NAME[name.as_str()];
                cap.add(
                    prop,
                    path,
                    no.clone(),
                    name,
                    Extra {
                        nonblocking,
                        ..Extra::default()
                    },
                )?;
            }
            for floor in FLOOR.findall(&command) {
                cap.floor(path, no.clone(), floor)?;
            }
            if found.is_empty() {
                cap.add(
                    "custom",
                    path,
                    no.clone(),
                    "command",
                    Extra {
                        nonblocking,
                        ..Extra::default()
                    },
                )?;
            }
        }
        if raised {
            unknown += 1;
        }
    }
    let tools: Map<String, Value> = cap
        .tools
        .iter()
        .map(|(prop, names)| (prop.clone(), json!(names)))
        .collect();
    Ok(json!({
        "schema": SCHEMA, "parser": parser(root)?, "revision": py::at(report, "revision")?,
        "hints": paths, "unresolved": unknown, "sources": cap.evidence, "counts": cap.totals,
        "weak": cap.weak, "tools": tools, "languages": languages, "native": applicable,
        "zero_floors": cap.zero_floors,
    }))
}

/// `_floor(record)`: only compare the sole observed coverage setting across the same configuration.
fn floor(record: &Value) -> Result<Option<Value>, Error> {
    let counts = py::at(record, "counts")?;
    if !py::eq(py::get(counts, "coverage", &Value::Null)?, &json!(1)) {
        return Ok(None);
    }
    let items = py::iterate(py::at(py::at(record, "sources")?, "coverage")?)?;
    if items.len() != 1 {
        return Err(Error::raised("ValueError"));
    }
    let item = &items[0];
    let minus = json!(-1);
    let threshold = py::get(item, "threshold", &minus)?;
    if py::le(&json!(0), threshold)? && py::truthy(py::get(item, "setting", &Value::Null)?) {
        return Ok(Some(item.clone()));
    }
    Ok(None)
}

/// `except (Error, KeyError, TypeError, OSError, ValueError)`.
fn caught(e: &Error) -> bool {
    py::is_error(e)
        || ["KeyError", "TypeError", "OSError", "ValueError"]
            .iter()
            .any(|cls| py::raised(e, cls))
}

/// `changes(c, project, records)`: keep the last source transition, including when an operator
/// indexes a second time.
pub fn changes(c: &Store, project: &Value, records: &Value) -> Result<Value, Error> {
    let old = match project {
        Value::String(id) => c.get("index", id)?,
        other => py::context_get(c, "index", other)?,
    }
    .unwrap_or_else(|| json!({}));
    let reference = py::get(&old, "readiness", &Value::Null)?;
    if !py::truthy(reference) {
        return Ok(Value::Null);
    }
    match changes_inner(c, &old, reference, records) {
        Err(e) if caught(&e) => Ok(Value::Null),
        other => other,
    }
}

fn changes_inner(
    c: &Store,
    old: &Value,
    reference: &Value,
    records: &Value,
) -> Result<Value, Error> {
    let raw = match reference {
        Value::String(h) => c.read_artifact(h)?,
        _ => return Err(Error::raised("TypeError")),
    };
    let data = match py::json::loads(&raw) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(
                FALLBACK,
                "readiness blob outside Rust's exact range",
            ));
        }
    };
    let empty = json!({});
    let prior = py::get(&data, "guardrails", &empty)?;
    if !py::truthy(prior) {
        return Ok(Value::Null);
    }
    let Value::Object(prior) = prior else {
        return Err(Error::raised("AttributeError"));
    };
    let Value::Object(records) = records else {
        return Err(Error::raised("AttributeError"));
    };
    let same_keys = prior.len() == records.len() && prior.keys().all(|k| records.contains_key(k));
    if !same_keys {
        return Ok(Value::Null);
    }
    let mut revisions = Map::new();
    for (k, r) in prior {
        revisions.insert(k.clone(), py::at(r, "revision")?.clone());
    }
    if !py::eq(&Value::Object(revisions), py::at(old, "sources")?) {
        return Ok(Value::Null);
    }
    for (k, r) in records {
        let before = prior.get(k).ok_or_else(|| Error::raised("KeyError"))?;
        if !py::eq(
            py::get(before, "parser", &Value::Null)?,
            py::at(r, "parser")?,
        ) {
            return Ok(Value::Null);
        }
    }
    let mut all_same = true;
    for (k, r) in records {
        if !py::eq(py::at(&prior[k], "revision")?, py::at(r, "revision")?) {
            all_same = false;
            break;
        }
    }
    if all_same {
        return Ok(py::get(&data, "guardrail_changes", &Value::Null)?.clone());
    }
    let mut rows = Vec::new();
    let mut names: Vec<&String> = records.keys().collect();
    names.sort();
    for name in names {
        let row = &records[name];
        let before = &prior[name];
        if py::eq(py::at(before, "revision")?, py::at(row, "revision")?) {
            continue;
        }
        let Value::Object(was) = py::at(before, "counts")? else {
            return Err(Error::raised("AttributeError"));
        };
        let Value::Object(now) = py::at(row, "counts")? else {
            return Err(Error::raised("AttributeError"));
        };
        let mut gone: Vec<&String> = was.keys().filter(|k| !now.contains_key(*k)).collect();
        gone.sort();
        for prop in gone {
            rows.push(json!({
                "repository": name, "property": prop, "change": "no_longer_observed",
                "incomplete": py::truthy(py::at(row, "unresolved")?),
            }));
        }
        let (a, b) = (floor(before)?, floor(row)?);
        if let (Some(a), Some(b)) = (a, b)
            && py::truthy(&a)
            && py::truthy(&b)
            && py::eq(py::at(&a, "setting")?, py::at(&b, "setting")?)
            && py::lt(py::at(&b, "threshold")?, py::at(&a, "threshold")?)?
        {
            rows.push(json!({
                "repository": name, "property": "coverage", "change": "lower_floor",
                "before": a["threshold"], "after": b["threshold"], "setting": a["setting"],
            }));
        }
    }
    Ok(json!({"previous": py::at(old, "sources")?, "observations": rows}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, root, unhex, vectors};

    /// `hints`, `capture` and `changes` against `vectors/port_y.json` (recorded by
    /// `vectors/gen_port_y.py`).
    #[test]
    fn matches_python() {
        let mut seen = 0;
        for case in vectors("port_y") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "guardrail_inventory.hints" => Ok(json!(hints(a[0].as_str().unwrap()))),
                "guardrail_inventory.capture" => {
                    let files: Vec<(String, Vec<u8>)> = a[0]
                        .as_object()
                        .unwrap()
                        .iter()
                        .map(|(k, v)| (k.clone(), unhex(v.as_str().unwrap())))
                        .collect();
                    capture(&root(), &files, &a[1], a[2].as_str().unwrap(), &a[3])
                }
                "guardrail_inventory.changes" => {
                    let (_h, c) = case_store(&case);
                    changes(&c, &a[0], &a[1])
                }
                _ => continue,
            };
            check(&case, got);
            seen += 1;
        }
        assert!(seen > 20, "{seen}");
    }
}
