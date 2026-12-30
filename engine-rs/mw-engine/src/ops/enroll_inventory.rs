//! `engine/enroll_inventory.py`: offline leads from explicit package declarations in selected
//! snapshots. No dependency resolution. A helper for enrollment; it owns no operations.
//!
//! Dependencies: `regex` for Python `re` with the same patterns, and `toml` 0.8 (TOML 1.0.0, the
//! version Python 3.14's `tomllib` reads) for `tomllib.loads`, and `serde` (=1.0.230) to read JSON
//! object keys in order and refuse duplicates as Python's hook does.
//!
//! Known limits against Python: a JSON or TOML document nested more than 128 levels deep, a TOML
//! integer outside 64 bits, and a JSON document using Python-only syntax (`NaN`, `Infinity`, a lone
//! surrogate escape) count as `invalid` here, where Python may read them.

use crate::py;
use regex::Regex;
use serde::de::{DeserializeSeed, Deserializer, Error as _, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashMap};
use std::fmt;
use std::sync::LazyLock;

pub const FILES: &[(&str, &str)] = &[
    ("package.json", "npm"),
    ("Cargo.toml", "cargo"),
    ("pyproject.toml", "python"),
    ("go.mod", "go"),
];

fn full(pattern: &str) -> Regex {
    Regex::new(&format!(r"\A(?:{pattern})\z")).expect("pattern")
}

static NAMES: LazyLock<[(&str, Regex); 4]> = LazyLock::new(|| {
    [
        ("npm", full(r"(?:@[a-z0-9_.-]+/)?[a-z0-9][a-z0-9_.-]*")),
        ("cargo", full(r"[A-Za-z0-9_-]+")),
        ("python", full(r"[A-Za-z0-9][A-Za-z0-9_.-]*")),
        ("go", full(r"[A-Za-z0-9_.~-]+(?:/[A-Za-z0-9_.~-]+)*")),
    ]
});
static SEPARATORS: LazyLock<Regex> = LazyLock::new(|| Regex::new("[-_.]+").expect("pattern"));
static ALIAS: LazyLock<Regex> = LazyLock::new(|| full(r"npm:((?:@[^/]+/)?[^@]+)(?:@[^:/]+)?"));
static REPO: LazyLock<Regex> = LazyLock::new(|| full(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"));
static PATH: LazyLock<Regex> = LazyLock::new(|| full(r"[a-zA-Z0-9._@+ /-]+"));
static SENSITIVE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("(?i)token|password|secret|credential").expect("pattern"));

/// `quality_inventory._PRIVATE` with `re.I`. A copy until `quality_inventory` is ported; a test
/// keeps it equal. Python's `\w` and `$` are spelled out for Rust's `regex`.
pub static QUALITY_PRIVATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)(^|/)(?:\.git|\.env(?:[.].*)?|\.npmrc|\.netrc|\.sentryclirc|\.pypirc|\.aws|id_rsa|credentials(?:\.[\p{L}\p{N}_]+)?|secrets?\.(?:ya?ml|json)|[^/]+\.(?:pem|der|pfx|key|p12|jks))(/|\n?\z)",
    )
    .expect("pattern")
});

/// A parse failure Python catches: ValueError, AttributeError, TypeError, RecursionError or
/// OverflowError.
#[derive(Debug)]
struct Invalid;

/// A declared path: `spec.get("path", False)`, a string or any other TOML value by truthiness.
#[derive(Debug, Clone)]
enum Local {
    Path(String),
    Flag(bool),
}

/// (package name when it is a string, section, local)
type Need = (Option<String>, String, Local);

/// A parsed manifest: its package name when it is a string, its needs, and its workspace size.
type Parsed = (Option<String>, Vec<Need>, Option<usize>);

/// Python's `{repository: {path: bytes}}`, in insertion order.
pub type Sources = [(String, Vec<(String, Vec<u8>)>)];

fn _name(kind: &str, name: Option<&str>) -> Option<String> {
    let name = name?;
    let pattern = &NAMES.iter().find(|(k, _)| *k == kind)?.1;
    if py::len(name) <= 256 && pattern.is_match(name) {
        if kind == "python" {
            Some(
                SEPARATORS
                    .replace_all(&name.to_lowercase(), "-")
                    .into_owned(),
            )
        } else {
            Some(name.to_string())
        }
    } else {
        None
    }
}

/// `json.loads(text, object_pairs_hook=_unique)`: a repeated key anywhere is a ValueError.
fn loads_unique(text: &str) -> Result<Value, Invalid> {
    let mut d = serde_json::Deserializer::from_str(text);
    let value = Unique.deserialize(&mut d).map_err(|_| Invalid)?;
    d.end().map_err(|_| Invalid)?;
    Ok(value)
}

struct Unique;

impl<'de> DeserializeSeed<'de> for Unique {
    type Value = Value;
    fn deserialize<D: Deserializer<'de>>(self, d: D) -> Result<Value, D::Error> {
        d.deserialize_any(Unique)
    }
}

impl<'de> Visitor<'de> for Unique {
    type Value = Value;
    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("JSON")
    }
    fn visit_bool<E>(self, v: bool) -> Result<Value, E> {
        Ok(Value::Bool(v))
    }
    fn visit_i64<E>(self, v: i64) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_u64<E>(self, v: u64) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_f64<E>(self, v: f64) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_str<E>(self, v: &str) -> Result<Value, E> {
        Ok(Value::String(v.to_string()))
    }
    fn visit_string<E>(self, v: String) -> Result<Value, E> {
        Ok(Value::String(v))
    }
    fn visit_unit<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Value, A::Error> {
        let mut items = Vec::new();
        while let Some(v) = seq.next_element_seed(Unique)? {
            items.push(v);
        }
        Ok(Value::Array(items))
    }
    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Value, A::Error> {
        let mut m = Map::new();
        while let Some(k) = map.next_key::<String>()? {
            let v = map.next_value_seed(Unique)?;
            if m.contains_key(&k) {
                return Err(A::Error::custom("duplicate key"));
            }
            m.insert(k, v);
        }
        Ok(Value::Object(m))
    }
}

fn _go(text: &str) -> Result<Parsed, Invalid> {
    let (mut module, mut block, mut needs) = (None::<String>, String::new(), Vec::<String>::new());
    let mut replaced = BTreeSet::new();
    for line in py::splitlines(text) {
        let mut words: Vec<&str> = py::split(line.split("//").next().unwrap_or(""));
        if words.is_empty() {
            continue;
        }
        if words == [")"] {
            block = String::new();
        } else if words.len() == 2 && words[1] == "(" {
            block = words[0].to_string();
        } else {
            let section = if block.is_empty() {
                words.remove(0).to_string()
            } else {
                block.clone()
            };
            if section == "module" && words.len() == 1 {
                if module.is_some() {
                    return Err(Invalid);
                }
                module = Some(words[0].to_string());
            }
            if section == "require" && words.len() == 2 && words[1].starts_with('v') {
                needs.push(words[0].to_string());
            }
            if section == "replace" && !words.is_empty() {
                replaced.insert(words[0].to_string());
            }
        }
    }
    if module.as_deref().is_none_or(str::is_empty) || !block.is_empty() {
        return Err(Invalid);
    }
    let needs = needs
        .into_iter()
        .filter(|k| !replaced.contains(k))
        .map(|k| (Some(k), "require".to_string(), Local::Flag(false)))
        .collect();
    Ok((module, needs, None))
}

/// `d.get(key, {})` on a TOML table, where anything but a table has no `.get` (AttributeError).
fn table(v: Option<&toml::Value>) -> Result<Option<&toml::Table>, Invalid> {
    match v {
        None => Ok(None),
        Some(toml::Value::Table(t)) => Ok(Some(t)),
        Some(_) => Err(Invalid),
    }
}

fn toml_truthy(v: &toml::Value) -> bool {
    match v {
        toml::Value::String(s) => !s.is_empty(),
        toml::Value::Integer(i) => *i != 0,
        toml::Value::Float(f) => *f != 0.0,
        toml::Value::Boolean(b) => *b,
        toml::Value::Datetime(_) => true,
        toml::Value::Array(a) => !a.is_empty(),
        toml::Value::Table(t) => !t.is_empty(),
    }
}

/// `members` checked as Python does: None, or a list of strings (its length), else ValueError.
fn members_of<T>(
    members: Option<&T>,
    list: impl Fn(&T) -> Option<Vec<bool>>,
) -> Result<Option<usize>, Invalid> {
    match members {
        None => Ok(None),
        Some(m) => match list(m) {
            Some(strings) if strings.iter().all(|s| *s) => Ok(Some(strings.len())),
            _ => Err(Invalid),
        },
    }
}

fn _parse(kind: &str, raw: &[u8]) -> Result<Parsed, Invalid> {
    let raw = raw.strip_prefix(b"\xef\xbb\xbf").unwrap_or(raw);
    let text = std::str::from_utf8(raw).map_err(|_| Invalid)?;
    if kind == "go" {
        return _go(text);
    }
    let mut needs: Vec<Need> = Vec::new();
    let (name, members);
    if kind == "npm" {
        let data = loads_unique(text)?;
        let data = data.as_object().ok_or(Invalid)?;
        name = data.get("name").and_then(Value::as_str).map(str::to_string);
        let mut m = data.get("workspaces");
        if let Some(Value::Object(w)) = m {
            m = w.get("packages");
        }
        let m = m.filter(|v| !v.is_null());
        for section in [
            "dependencies",
            "devDependencies",
            "peerDependencies",
            "optionalDependencies",
        ] {
            let Some(declared) = data.get(section) else {
                continue;
            };
            let declared = declared.as_object().ok_or(Invalid)?;
            for (key, value) in declared {
                let Some(value) = value.as_str() else {
                    continue;
                };
                if value.starts_with("npm:") {
                    if let Some(alias) = ALIAS.captures(value) {
                        needs.push((
                            Some(alias[1].to_string()),
                            section.into(),
                            Local::Flag(false),
                        ));
                    }
                } else if value.starts_with("workspace:") {
                    needs.push((Some(key.clone()), section.into(), Local::Flag(true)));
                } else if !value.is_empty() && !value.chars().any(|c| ":/#".contains(c)) {
                    needs.push((Some(key.clone()), section.into(), Local::Flag(false)));
                }
            }
        }
        members = members_of(m, |v| {
            v.as_array()
                .map(|a| a.iter().map(Value::is_string).collect())
        })?;
    } else if kind == "cargo" {
        let data: toml::Table = toml::from_str(text).map_err(|_| Invalid)?;
        name = table(data.get("package"))?
            .and_then(|p| p.get("name"))
            .and_then(toml::Value::as_str)
            .map(str::to_string);
        let workspace = table(data.get("workspace"))?;
        let m = workspace.and_then(|w| w.get("members"));
        for section in [
            "dependencies",
            "build-dependencies",
            "dev-dependencies",
            "workspace.dependencies",
        ] {
            let declarations = if section == "workspace.dependencies" {
                workspace
            } else {
                Some(&data)
            };
            let key = section.rsplit('.').next().unwrap_or(section);
            let Some(declared) = table(declarations.and_then(|d| d.get(key)))? else {
                continue;
            };
            for (key, value) in declared {
                let empty = toml::Table::new();
                let spec = match value {
                    toml::Value::Table(t) => t,
                    _ => &empty,
                };
                let applies = matches!(value, toml::Value::Table(_) | toml::Value::String(_))
                    && !spec.contains_key("git")
                    && !spec.get("workspace").is_some_and(toml_truthy);
                if applies {
                    let package = match spec.get("package") {
                        None => Some(key.clone()),
                        Some(v) => v.as_str().map(str::to_string),
                    };
                    let local = match spec.get("path") {
                        None => Local::Flag(false),
                        Some(toml::Value::String(s)) => Local::Path(s.clone()),
                        Some(v) => Local::Flag(toml_truthy(v)),
                    };
                    needs.push((package, section.into(), local));
                }
            }
        }
        members = members_of(m, |v| {
            v.as_array()
                .map(|a| a.iter().map(toml::Value::is_str).collect())
        })?;
    } else {
        let data: toml::Table = toml::from_str(text).map_err(|_| Invalid)?;
        let project = table(data.get("project"))?;
        let tools = table(data.get("tool"))?;
        name = project
            .and_then(|p| p.get("name"))
            .and_then(toml::Value::as_str)
            .map(str::to_string);
        let uv = table(tools.and_then(|t| t.get("uv")))?;
        let workspace = table(uv.and_then(|u| u.get("workspace")))?;
        let m = workspace.and_then(|w| w.get("members"));
        let empty = toml::Value::Array(Vec::new());
        let mut groups = vec![(
            "project.dependencies",
            project
                .and_then(|p| p.get("dependencies"))
                .unwrap_or(&empty),
        )];
        if let Some(optional) = table(project.and_then(|p| p.get("optional-dependencies")))? {
            groups.extend(
                optional
                    .values()
                    .map(|v| ("project.optional-dependencies", v)),
            );
        }
        for (section, items) in groups {
            let items = items.as_array().ok_or(Invalid)?;
            for item in items {
                let item = item.as_str().ok_or(Invalid)?;
                if let Some(package) = requirement(item) {
                    needs.push((
                        Some(package.to_string()),
                        section.into(),
                        Local::Flag(false),
                    ));
                }
            }
        }
        members = members_of(m, |v| {
            v.as_array()
                .map(|a| a.iter().map(toml::Value::is_str).collect())
        })?;
    }
    Ok((name, needs, members))
}

/// `re.match(r"([A-Za-z0-9_.-]+)\s*(?:\[[^\]]*\]\s*)?(?=$|[;(<>=!~])", item)[1]`, by hand because
/// Rust's `regex` has no lookahead. The greedy position is the only one the lookahead can accept.
fn requirement(item: &str) -> Option<&str> {
    let end = item
        .find(|c: char| !(c.is_ascii_alphanumeric() || "_.-".contains(c)))
        .unwrap_or(item.len());
    if end == 0 {
        return None;
    }
    let skip = |at: usize| {
        item[at..]
            .find(|c: char| !py::isspace(c))
            .map_or(item.len(), |i| at + i)
    };
    let mut at = skip(end);
    if item[at..].starts_with('[')
        && let Some(close) = item[at + 1..].find(']')
    {
        at = skip(at + 1 + close + 1);
    }
    let rest = &item[at..];
    let ok = rest.is_empty() || rest == "\n" || rest.starts_with(|c: char| ";(<>=!~".contains(c));
    ok.then(|| &item[..end])
}

fn dirname(p: &str) -> &str {
    let i = p.rfind('/').map_or(0, |i| i + 1);
    let head = &p[..i];
    if !head.is_empty() && head.chars().any(|c| c != '/') {
        head.trim_end_matches('/')
    } else {
        head
    }
}

pub(crate) fn join(parts: &[&str]) -> String {
    let mut path = parts[0].to_string();
    for b in &parts[1..] {
        if b.starts_with('/') {
            path = b.to_string();
        } else if path.is_empty() || path.ends_with('/') {
            path.push_str(b);
        } else {
            path.push('/');
            path.push_str(b);
        }
    }
    path
}

pub(crate) fn normpath(path: &str) -> String {
    if path.is_empty() {
        return ".".into();
    }
    let mut initial = usize::from(path.starts_with('/'));
    if path.starts_with("//") && !path.starts_with("///") {
        initial = 2;
    }
    let mut comps: Vec<&str> = Vec::new();
    for comp in path.split('/') {
        if comp.is_empty() || comp == "." {
            continue;
        }
        if comp != ".."
            || (initial == 0 && comps.is_empty())
            || comps.last().is_some_and(|c| *c == "..")
        {
            comps.push(comp);
        } else if !comps.is_empty() {
            comps.pop();
        }
    }
    let path = "/".repeat(initial) + &comps.join("/");
    if path.is_empty() { ".".into() } else { path }
}

/// Consumer -> unique provider. Keep package identifiers and version expressions in memory only.
/// `sources` is Python's `{repository: {path: bytes}}` in insertion order.
pub fn relationships(sources: &Sources) -> Value {
    let mut reports = Map::new();
    let mut providers: HashMap<(String, String), Vec<(String, String)>> = HashMap::new();
    let mut pending: Vec<(String, String, String, String, String, String)> = Vec::new();
    let (mut paths, mut manifests, mut bytes, mut skipped, mut invalid, mut ambiguous) =
        (0i64, 0i64, 0usize, 0i64, 0i64, 0i64);
    let mut truncated = sources.len() > 64;
    let mut repos: Vec<_> = sources.iter().take(64).collect();
    repos.sort_by(|a, b| a.0.cmp(&b.0));
    for (repo, files) in repos {
        if !REPO.is_match(repo) {
            skipped += 1;
            continue;
        }
        let mut report = json!({"manifests": 0, "packages": 0, "locations": [], "workspaces": [], "internal": []});
        for (path, raw) in files {
            if paths >= 200_000 {
                truncated = true;
                break;
            }
            paths += 1;
            let base = path.rsplit('/').next().unwrap_or(path);
            let Some(&(_, kind)) = FILES.iter().find(|(f, _)| *f == base) else {
                continue;
            };
            let parts: BTreeSet<&str> = path.split('/').collect();
            if py::len(path) > 220
                || !PATH.is_match(path)
                || QUALITY_PRIVATE.is_match(path)
                || SENSITIVE.is_match(path)
                || ["", "..", ".", "node_modules", "vendor", ".venv", "fixtures"]
                    .iter()
                    .any(|p| parts.contains(p))
            {
                skipped += 1;
                continue;
            }
            if raw.len() > 256 * 1024 || manifests >= 512 || bytes + raw.len() > 4 * 1024 * 1024 {
                truncated = true;
                continue;
            }
            manifests += 1;
            bytes += raw.len();
            let Ok((name, needs, members)) = _parse(kind, raw) else {
                invalid += 1;
                continue;
            };
            report["manifests"] = json!(report["manifests"].as_i64().unwrap_or(0) + 1);
            if let Some(n) = members {
                let workspaces = report["workspaces"].as_array_mut().expect("list");
                if workspaces.len() < 8 {
                    workspaces.push(json!({"kind": kind, "path": path, "patterns": n}));
                } else {
                    truncated = true;
                }
            }
            if let Some(package) = _name(kind, name.as_deref()) {
                report["packages"] = json!(report["packages"].as_i64().unwrap_or(0) + 1);
                providers
                    .entry((kind.to_string(), package))
                    .or_default()
                    .push((repo.clone(), path.clone()));
                let locations = report["locations"].as_array_mut().expect("list");
                if locations.len() < 16 {
                    locations.push(json!({"kind": kind, "path": path}));
                } else {
                    truncated = true;
                }
            }
            for (key, section, local) in needs {
                if pending.len() >= 32768 {
                    truncated = true;
                    break;
                }
                let expected = match &local {
                    Local::Path(local) => normpath(&join(&[dirname(path), local, "Cargo.toml"])),
                    Local::Flag(true) => "*".into(),
                    Local::Flag(false) => String::new(),
                };
                if let Some(package) = _name(kind, key.as_deref()) {
                    pending.push((
                        repo.clone(),
                        path.clone(),
                        kind.into(),
                        package,
                        section,
                        expected,
                    ));
                }
            }
        }
        reports.insert(repo.clone(), report);
    }

    pending.sort();
    let mut pairs: Vec<((String, String), Vec<Value>)> = Vec::new();
    for (source, path, kind, package, section, local) in pending {
        let candidates = providers
            .get(&(kind.clone(), package))
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        if candidates.len() != 1 {
            ambiguous += i64::from(candidates.len() > 1);
            continue;
        }
        let (target, manifest) = &candidates[0];
        let row = json!({"kind": kind, "source": path, "target": manifest, "section": section});
        let (rows, limit) = if source == *target {
            if path == *manifest || !(local.is_empty() || local == "*" || local == *manifest) {
                continue;
            }
            let internal = reports[&source]["internal"].as_array_mut();
            (internal.expect("list"), 16)
        } else if !local.is_empty() {
            continue;
        } else {
            let key = (source.clone(), target.clone());
            match pairs.iter().position(|(k, _)| *k == key) {
                Some(i) => (&mut pairs[i].1, 3),
                None if pairs.len() >= 128 => {
                    truncated = true;
                    continue;
                }
                None => {
                    pairs.push((key, Vec::new()));
                    (&mut pairs.last_mut().expect("pair").1, 3)
                }
            }
        };
        if rows.len() < limit {
            if !rows.iter().any(|r| py::eq(r, &row)) {
                rows.push(row);
            }
        } else {
            truncated = true;
        }
    }
    let edges: Vec<Value> = pairs
        .into_iter()
        .map(|((a, b), rows)| json!({"from": a, "to": b, "evidence": rows}))
        .collect();
    json!({
        "advisory": true, "edges": edges, "repositories": reports,
        "coverage": {"paths": paths, "manifests": manifests, "bytes": bytes, "skipped": skipped,
                     "invalid": invalid, "ambiguous": ambiguous, "truncated": truncated},
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).expect("hex"))
            .collect()
    }

    /// Vectors recorded from Python by `tests/vectors/enroll_inventory.py`.
    #[test]
    fn relationships_match_python() {
        let vectors: Value =
            serde_json::from_str(include_str!("../../tests/vectors/enroll_inventory.json"))
                .expect("vectors");
        for case in vectors.as_array().expect("cases") {
            let sources: Vec<_> = case["sources"]
                .as_array()
                .expect("sources")
                .iter()
                .map(|repo| {
                    let files = repo[1]
                        .as_array()
                        .expect("files")
                        .iter()
                        .map(|f| {
                            (
                                f[0].as_str().expect("path").to_string(),
                                unhex(f[1].as_str().expect("hex")),
                            )
                        })
                        .collect();
                    (repo[0].as_str().expect("repo").to_string(), files)
                })
                .collect();
            let got = relationships(&sources);
            assert_eq!(
                mw_core::canonical(&got).expect("canonical"),
                mw_core::canonical(&case["result"]).expect("canonical"),
                "{}",
                case["name"]
            );
            // Insertion order matters too: Python's json.dumps without sort_keys.
            assert_eq!(
                py::dumps(&got, &py::Dumps::default()),
                case["text"].as_str().expect("text"),
                "{}",
                case["name"]
            );
        }
    }

    #[test]
    fn private_pattern_matches_quality_inventory() {
        let source = std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../engine/quality_inventory.py"
        ))
        .expect("quality_inventory.py");
        let start = source.find("_PRIVATE = re.compile(").expect("_PRIVATE");
        let block = &source[start..start + source[start..].find("re.I,").expect("flags")];
        let pattern: String = block
            .lines()
            .skip(1)
            .map(|l| {
                l.trim()
                    .trim_start_matches("r\"")
                    .trim_end_matches(',')
                    .trim_end_matches('"')
            })
            .collect();
        let rust = pattern
            .replace(r"\w", r"[\p{L}\p{N}_]")
            .replace("|$)", r"|\n?\z)");
        assert_eq!(format!("(?i){rust}"), QUALITY_PRIVATE.as_str());
    }

    #[test]
    fn posix_paths() {
        assert_eq!(
            normpath(&join(&[dirname("app/Cargo.toml"), "../lib", "Cargo.toml"])),
            "lib/Cargo.toml"
        );
        assert_eq!(normpath("//a/./b/../c/"), "//a/c");
        assert_eq!(normpath("../../x"), "../../x");
        assert_eq!(normpath("/../x"), "/x");
        assert_eq!(join(&["a", "/b", "c"]), "/b/c");
        assert_eq!(dirname("///x"), "///");
        assert_eq!(dirname("a//b"), "a");
    }
}
