//! `engine/guidance_patterns.py`: bounded, advisory inspection of one in-memory Git snapshot. No
//! path is opened. Helpers only (no operations); `guidance.rs` calls `scan`.

use crate::py;
use crate::pylib::re::Regex;
use crate::pylib::{path as posixpath, text};
use serde_json::{Map, Value, json};
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

pub const MAX_FILES: usize = 20000;
pub const MAX_BYTES: i64 = 8 << 20;
pub const MAX_FILE: usize = 256 << 10;
pub const MAX_ROWS: usize = 256;
pub const MAX_LINE: usize = 768;

fn message(code: &str) -> &'static str {
    match code {
        "import.missing" => {
            "Relative guidance import absent from this snapshot. Check the path and inventory."
        }
        "import.outside" => {
            "Import resolves outside this repository. Confirm origin and authority separately."
        }
        "import.cycle" => "Relative guidance imports form a cycle. Check loader handling.",
        "import.duplicate" => "Same file imported twice. Check whether the loader deduplicates it.",
        "skill.duplicate" => {
            "Same skill name and definition. Check whether both registrations are active."
        }
        "skill.conflict" => {
            "Same skill name with different definitions. Compare scope and loader precedence."
        }
        "instruction.duplicate" => {
            "Repeated unconditional direction in overlapping scope. Compare effective loads."
        }
        "instruction.conflict" => {
            "Opposite directions for the same action. Check precedence and intended scope."
        }
        "ritual.delegation" => {
            "Unconditional delegation instruction. Compare optional coordination at equal authority."
        }
        "ritual.reviewer" => {
            "Recurring reviewer instruction. Verify which independent checks are required."
        }
        "ritual.budget" => {
            "Fixed action count. Distinguish a strategy preference from an authorized limit."
        }
        "harness.delegation" => {
            "Fixed delegation setting or loop. Verify reachability and compare optional dispatch."
        }
        "harness.reviewer" => {
            "Per-call or repeated reviewer invocation. Check independent roles and measured benefit."
        }
        "harness.budget" => {
            "Literal agent action limit. Trace its authority before testing alternative allocations."
        }
        _ => "Inspection bound reached. Review the remaining inventory separately.",
    }
}

static PATH: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[a-zA-Z0-9_./+ -]{1,300}"));
const GUIDES: &[&str] = &[
    "agents.md",
    "agents.override.md",
    "claude.md",
    "gemini.md",
    "skill.md",
    "instructions.md",
    "copilot-instructions.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
];
const LANG: &[&str] = &[".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".sh"];
static HARNESS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?:^|[./_-])(?:agents?|harness|orchestrat(?:e|or|ion)|dispatch(?:er)?|",
        r"prompts?|runners?|workers?|hooks?|codex|claude|workflows?|tool_calls?)(?:$|[./_-])"
    ))
});
static IMPORT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r#"(?:@(?:import\s+)?|!include\s+)[`"]?([./a-zA-Z0-9_+-]{1,300}\."#,
        r#"(?:md|mdc|txt|rules))[`"]?"#
    ))
});
static PROTECTED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"\b(?:security|secrets?|credentials?|permissions?|approval|consent|safety|",
        r"billing|dollars?|spend|cost|privacy|compliance|regulatory|independent|",
        r"authori[sz]\w*|production|deployment|release|untrusted|quota|policy|payments?)\b|[$€£]"
    ))
});
static DIRECTIVE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?:(always|never|must not|must|do not|you must not|you must) )?",
        r"((?:use|delegate|invoke|run|call|load|spawn|launch|start|ask|request|assign|",
        r"create|limit|stop|review|consult|perform|write|send|read) .+)"
    ))
});
static RECURRING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"\b(?:before|after|for|on|at) (?:each|every|all) ",
        r"(?:single )?(?:tool |model |agent )?(?:calls?|steps?|actions?|turns?|requests?|tasks?)\b"
    ))
});
const NUMBER: &str = r"(?:[1-9][0-9]{0,3}|one|two|three|four|five|six|seven|eight|nine|ten)";
static AGENTS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r"^(?:delegate\b|(?:spawn|launch|start|use|assign|create) (?:at least |exactly )?(?:(?:a|an|the|{NUMBER}) )?(?:parallel )?(?:sub[- ]?)?agents?\b)"
    ))
});
static COUNT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r"\b{NUMBER} (?:tool calls?|turns?|reasoning steps?|review rounds?|agent calls?)\b"
    ))
});
static SETTING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(concat!(
        r"^(?:(?:export|const|let|var|readonly|self\.|this\.)\s*)?",
        r#"["']?([a-zA-Z_]{3,50})["']?\s*(?::\s*(?:bool|int|number|boolean)\s*)?[:=]\s*"#,
        r"(true|[1-9][0-9]{0,3})\s*[,;]?\s*$"
    ))
});
const FLAGS: &[(&str, &[&str])] = &[
    (
        "delegation",
        &[
            "forcedelegation",
            "requiredelegation",
            "alwaysdelegate",
            "forcesubagents",
            "requiresubagents",
            "alwaysusesubagents",
        ],
    ),
    (
        "reviewer",
        &[
            "revieweverycall",
            "revieweverytoolcall",
            "revieweachtoolcall",
            "reviewpercall",
            "revieweveryturn",
            "alwaysreviewtoolcalls",
            "revieweachcall",
        ],
    ),
    (
        "budget",
        &[
            "maxtoolcalls",
            "maxagentturns",
            "maxagentsteps",
            "maxreasoningsteps",
            "maxtoolcallsperturn",
            "toolcallbudget",
            "maxreviewrounds",
        ],
    ),
];
static REVIEWER_CALL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(r"^(?:await )?(?:run_?reviewer|review_?call|invoke_?reviewer)\(")
});
static CALL_LOOP: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^for (?:\w+ in (?:tool_)?calls:|\(const \w+ of toolCalls\))"));
static AGENT_CALL: LazyLock<Regex> =
    LazyLock::new(|| Regex::icase(r"^(?:await )?(?:spawn_?agent|delegate)\("));
static RANGE_LOOP: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"for \w+ in range\([2-9]\):"));
static SKILL_NAME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"name:\s*['"]?([\w.-]{1,90})['"]?\s*"#));
static BULLET: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^(?:[-*+] |\d+\. )"));
static CONDITIONAL: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b(?:unless|when|if|except|may|might|optional|consider)\b"));
static REVIEWER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\breview(?:er|ers)?\b"));
static LIMITED: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b(?:exactly|at most|no more than|limit|stop after)\b"));

/// `safe(path)`.
pub fn safe(path: &str) -> bool {
    PATH.fullmatch(path).is_some()
        && !path
            .split('/')
            .any(|p| matches!(p, "" | "." | "..") || p.starts_with(".env"))
}

/// `guide(path)` for a lowercased path.
pub fn guide(path: &str) -> bool {
    let name = posixpath::basename(path);
    if GUIDES.contains(&name)
        || name.ends_with(".instructions.md")
        || name.ends_with(".mdc")
        || name.ends_with(".rules")
    {
        return true;
    }
    let parts: Vec<&str> = path.split('/').collect();
    name.ends_with(".md")
        && parts[..parts.len() - 1].iter().any(|p| {
            matches!(
                *p,
                "instructions" | "agents" | "prompts" | "rules" | "skills" | ".claude" | ".codex"
            )
        })
}

/// `harness(line, prior)`: a literal setting or loop in agent harness code.
pub fn harness(line: &str, prior: &str) -> Option<&'static str> {
    if let Some(m) = SETTING.fullmatch(line) {
        let name = text::lower(&m.get(1).replace('_', ""));
        let enabled = text::lower(m.get(2)) == "true";
        for (kind, names) in FLAGS {
            if names.contains(&name.as_str()) && enabled == (*kind != "budget") {
                return Some(match *kind {
                    "delegation" => "harness.delegation",
                    "reviewer" => "harness.reviewer",
                    _ => "harness.budget",
                });
            }
        }
    }
    if REVIEWER_CALL.match_(line).is_some() && (line == prior || CALL_LOOP.match_(prior).is_some())
    {
        return Some("harness.reviewer");
    }
    if AGENT_CALL.match_(line).is_some() && RANGE_LOOP.fullmatch(prior).is_some() {
        return Some("harness.delegation");
    }
    None
}

struct Findings(Vec<Value>);

impl Findings {
    fn emit(&mut self, code: &str, path: &str, line: usize, source: Option<&str>) {
        if self.0.len() >= MAX_ROWS {
            return;
        }
        let mut row = json!({"code": code, "path": path, "line": line, "detail": message(code)});
        if let Some(source) = source.filter(|s| !s.is_empty()) {
            row["source"] = json!(source);
        }
        self.0.push(row);
    }
}

/// `scan(files)`: advisory evidence only. Never infer that a rule may be relaxed.
pub fn scan(files: &Map<String, Value>) -> Vec<Value> {
    let mut f = Findings(Vec::new());
    if files.len() > MAX_FILES {
        f.emit("scan.limit", ".", 1, None);
        return f.0;
    }
    let mut paths: Vec<&str> = files
        .keys()
        .map(String::as_str)
        .filter(|p| safe(p))
        .collect();
    paths.sort();
    let mut imports: Vec<(String, Vec<(String, usize)>)> = Vec::new();
    let mut skills: HashMap<String, (String, [u8; 32])> = HashMap::new();
    let mut rules: HashMap<(String, String), (String, bool)> = HashMap::new();
    let mut budget = MAX_BYTES;
    let mut queue: Vec<String> = paths
        .iter()
        .filter(|p| guide(&text::lower(p)))
        .map(|p| p.to_string())
        .collect();
    // Follow local directives only inside the supplied map, never the filesystem.
    let mut pending: HashSet<String> = queue.iter().cloned().collect();
    queue.extend(
        paths
            .iter()
            .filter(|p| {
                let lower = text::lower(p);
                LANG.iter().any(|e| lower.ends_with(e)) && HARNESS.is_match(&lower)
            })
            .map(|p| p.to_string()),
    );
    let mut q = 0;
    while q < queue.len() {
        let path = queue[q].clone();
        q += 1;
        if f.0.len() >= MAX_ROWS {
            break;
        }
        let Some(body) = files[path.as_str()]
            .as_str()
            .filter(|t| py::len(t) <= MAX_FILE)
        else {
            f.emit("scan.limit", &path, 1, None);
            continue;
        };
        budget -= body.len() as i64;
        if budget < 0 {
            f.emit("scan.limit", &path, 1, None);
            break;
        }
        if body.len() > MAX_FILE {
            f.emit("scan.limit", &path, 1, None);
            continue;
        }
        let lines = text::splitlines(body);
        let skill = text::lower(posixpath::basename(&path)) == "skill.md";
        let mut scope = posixpath::dirname(&path).to_string();
        if matches!(
            posixpath::basename(&scope),
            ".claude" | ".codex" | ".github"
        ) {
            scope = posixpath::dirname(&scope).to_string();
        }
        if skill && !lines.is_empty() && text::strip(lines[0]) == "---" {
            for (i, item) in lines.iter().enumerate().take(60).skip(1) {
                if text::strip(item) == "---" {
                    break;
                }
                if let Some(name) = SKILL_NAME.fullmatch(item) {
                    let key = text::lower(name.get(1));
                    let normalized = text::strip(body).replace("\r\n", "\n");
                    let fingerprint = mw_core::sha256(normalized.as_bytes());
                    if let Some((source, earlier)) = skills.get(&key) {
                        // One canonical skill is rendered into two host-specific discovery paths.
                        let native = [
                            "skills/millwright/SKILL.md",
                            ".agents/skills/millwright/SKILL.md",
                            ".claude/skills/millwright/SKILL.md",
                        ];
                        let both_native =
                            native.contains(&path.as_str()) && native.contains(&source.as_str());
                        if fingerprint != *earlier || !both_native {
                            let code = if fingerprint == *earlier {
                                "skill.duplicate"
                            } else {
                                "skill.conflict"
                            };
                            let source = source.clone();
                            f.emit(code, &path, i + 1, Some(&source));
                        }
                    } else {
                        skills.insert(key, (path.clone(), fingerprint));
                    }
                    break;
                }
            }
        }
        let (mut prior, mut fence, mut comment) = (String::new(), String::new(), false);
        let mut seen: HashSet<String> = HashSet::new();
        for (index, raw) in lines.iter().enumerate() {
            let number = index + 1;
            if f.0.len() >= MAX_ROWS {
                break;
            }
            if py::len(raw) > MAX_LINE {
                prior.clear();
                continue;
            }
            let line = text::strip(raw);
            if !pending.contains(&path) {
                if let Some(code) = harness(line, &prior) {
                    f.emit(code, &path, number, None);
                }
                prior = line.to_string();
                continue;
            }
            if line.starts_with("```") || line.starts_with("~~~") {
                let head = py::slice(line, None, Some(3));
                if fence.is_empty() || fence == head {
                    fence = if fence.is_empty() {
                        head
                    } else {
                        String::new()
                    };
                }
                continue;
            }
            if !fence.is_empty() {
                continue;
            }
            if comment || line.contains("<!--") {
                comment = !line.contains("-->");
                continue;
            }
            if line.is_empty()
                || line.starts_with('>')
                || line.starts_with('#')
                || raw.starts_with("    ")
                || raw.starts_with('\t')
            {
                continue;
            }
            if let Some(reference) = IMPORT.fullmatch(line) {
                let target = posixpath::normpath(&posixpath::join(
                    posixpath::dirname(&path),
                    reference.get(1),
                ));
                if !safe(&target) {
                    f.emit("import.outside", &path, number, None);
                } else if !files.contains_key(&target) {
                    f.emit("import.missing", &path, number, None);
                } else if seen.contains(&target) {
                    f.emit("import.duplicate", &path, number, Some(&target));
                } else {
                    seen.insert(target.clone());
                    match imports.iter_mut().find(|(p, _)| *p == path) {
                        Some((_, edges)) => edges.push((target.clone(), number)),
                        None => imports.push((path.clone(), vec![(target.clone(), number)])),
                    }
                    if !pending.contains(&target) {
                        queue.push(target.clone());
                        pending.insert(target);
                    }
                }
                continue;
            }
            let stripped = BULLET.remove(line).replace("**", "").replace('`', "");
            let lowered = text::lower(&stripped);
            let clean = text::split(text::rstrip_chars(&lowered, ".!")).join(" ");
            if PROTECTED.is_match(&clean) || CONDITIONAL.is_match(&clean) {
                continue;
            }
            let recurring = RECURRING.is_match(&clean);
            let without = RECURRING.remove(&clean);
            let Some(directive) = DIRECTIVE.fullmatch(text::strip_chars(&without, " ,:")) else {
                continue;
            };
            let (modifier, action) = (directive.group(1), directive.get(2));
            let negative = matches!(
                modifier,
                Some("never" | "must not" | "do not" | "you must not")
            );
            if !recurring && (modifier.is_some() || text::split(action).len() >= 4) {
                let key = (scope.clone(), action.to_string());
                if let Some((source, earlier)) = rules.get(&key) {
                    let code = if *earlier == negative {
                        "instruction.duplicate"
                    } else {
                        "instruction.conflict"
                    };
                    let source = source.clone();
                    f.emit(code, &path, number, Some(&source));
                } else {
                    rules.insert(key, (path.clone(), negative));
                }
            }
            if !negative
                && AGENTS.is_match(action)
                && (modifier.is_some() || recurring || action.contains("exactly "))
            {
                f.emit("ritual.delegation", &path, number, None);
            }
            if recurring && !negative && REVIEWER.is_match(action) {
                f.emit("ritual.reviewer", &path, number, None);
            }
            if COUNT.is_match(action) && LIMITED.is_match(action) {
                f.emit("ritual.budget", &path, number, None);
            }
        }
    }
    // Iterative DFS bounds work by distinct files and edges even on deep cycles.
    let edges_of = |node: &str| -> Vec<(String, usize)> {
        imports
            .iter()
            .find(|(p, _)| p == node)
            .map(|(_, e)| e.clone())
            .unwrap_or_default()
    };
    let (mut active, mut done): (HashSet<String>, HashSet<String>) = Default::default();
    for (origin, _) in &imports {
        if done.contains(origin) {
            continue;
        }
        // (node, its import edges as (target, line), next edge to follow)
        type Frame = (String, Vec<(String, usize)>, usize);
        let mut stack: Vec<Frame> = vec![(origin.clone(), edges_of(origin), 0)];
        active.insert(origin.clone());
        while let Some((node, edges, at)) = stack.last_mut() {
            let edge = edges.get(*at).cloned();
            *at += 1;
            let node = node.clone();
            match edge {
                None => {
                    stack.pop();
                    active.remove(&node);
                    done.insert(node);
                }
                Some((target, line)) if active.contains(&target) => {
                    f.emit("import.cycle", &node, line, Some(&target));
                }
                Some((target, _)) if !done.contains(&target) => {
                    active.insert(target.clone());
                    let next = edges_of(&target);
                    stack.push((target, next, 0));
                }
                Some(_) => {}
            }
        }
    }
    if f.0.len() == MAX_ROWS
        && let Some(last) = f.0.pop()
    {
        let path = last["path"].as_str().unwrap_or_default().to_string();
        let line = last["line"].as_u64().unwrap_or(1) as usize;
        f.emit("scan.limit", &path, line, None);
    }
    f.0
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Vectors recorded from the Python module by `vectors/generate.py`.
    #[test]
    fn matches_python_vectors() {
        let cases: Value =
            serde_json::from_str(include_str!("../../vectors/guidance_patterns.json")).unwrap();
        for case in cases.as_array().unwrap() {
            let files = crate::pylib::vector_files(&case["files"]);
            let got = Value::Array(scan(&files));
            assert_eq!(
                mw_core::canonical(&got).unwrap(),
                mw_core::canonical(&case["expected"]).unwrap(),
                "{}",
                case["name"]
            );
        }
    }
}
