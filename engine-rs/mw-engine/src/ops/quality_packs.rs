//! `engine/quality_packs.py`, the controller side: opt-in language checks that run only the
//! installed analyzers, never the submitted files. Helpers only (no operations); `quality.rs`
//! calls `run` and `prove` and reads `PACKS` and `RULES`.
//!
//! The Python analyzer (`_python`, `_python_main`) reads client Python source with Python's own
//! `ast` and `tokenize`. It stays Python, as PORTING.md's "What stays Python" requires: it runs as
//! the payload `engine/quality_packs.py` in a fresh `python3 -I -S -B` process, exactly as the
//! controller already runs it, and returns JSON. The React and Ruby analyzers are likewise
//! payloads (`quality_react.js`, `quality_ruby.rb`).

use crate::py;
use crate::pylib::json::{self as pyjson, J, Options};
use mw_store::{Error, FALLBACK, require};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub const PACKS: &[(&str, &str)] = &[
    (
        "python",
        "Python syntax, SQL parameters, process invocation, defaults, exception handling and suppressions",
    ),
    (
        "react",
        "TypeScript and React syntax, UI boundaries, component lifetime, accessible controls and tokens",
    ),
    (
        "ruby",
        "Ruby syntax, indirect dispatch, query construction, parameter scope, callbacks and suppressions",
    ),
];

fn suffixes(pack: &str) -> &'static [&'static str] {
    match pack {
        "python" => &[".py", ".pyi", ".pyw"],
        "react" => &[".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"],
        _ => &[".rb", ".rake", ".gemspec", ".ru"],
    }
}

// Evidence and messages live here so every adapter has the same finding interface.
pub const RULES: &[(&str, &str, &str)] = &[
    (
        "py.syntax",
        "error",
        "Python cannot parse or compile this source.",
    ),
    (
        "py.mutable-default",
        "error",
        "Allocate mutable defaults per call or use an explicit shared object.",
    ),
    (
        "py.dynamic-shell",
        "error",
        "Pass an argv sequence without a shell for variable input.",
    ),
    (
        "py.sql-value",
        "error",
        "Bind query values through the database API instead of formatting the query.",
    ),
    (
        "py.silent-exception",
        "warning",
        "Handle a specific expected exception or report the failure.",
    ),
    (
        "py.suppression",
        "warning",
        "Explain the local suppression in the comment.",
    ),
    (
        "ui.syntax",
        "error",
        "The TypeScript or JSX parser rejected this source.",
    ),
    (
        "ui.view-hook",
        "warning",
        "Keep a presentation view independent of hooks. Pass the result as a prop.",
    ),
    (
        "ui.nested-component",
        "warning",
        "Move the component out of the render function to preserve its identity.",
    ),
    (
        "ui.icon-label",
        "error",
        "Provide an accessible name for the icon-only action.",
    ),
    (
        "ui.raw-color",
        "warning",
        "Use a design token for this hardcoded presentation color.",
    ),
    (
        "ui.native-boundary",
        "warning",
        "Import platform controls through the shared UI layer.",
    ),
    (
        "ui.fixture-import",
        "error",
        "Keep test fixture dependencies outside runtime code.",
    ),
    (
        "ui.suppression",
        "warning",
        "Explain why the lint or type-check exception is needed.",
    ),
    (
        "rb.syntax",
        "error",
        "The Ruby parser rejected this source.",
    ),
    (
        "rb.dynamic-send",
        "warning",
        "Review dynamic method dispatch. Prefer an explicit set of allowed methods.",
    ),
    (
        "rb.sql-value",
        "error",
        "Use bound parameters or structured predicates instead of interpolating SQL.",
    ),
    (
        "rb.unfiltered-params",
        "error",
        "Select permitted request fields before assigning attributes.",
    ),
    (
        "rb.unscoped-skip",
        "warning",
        "Limit the skipped callback to intended actions or a condition.",
    ),
    (
        "rb.direct-write",
        "warning",
        "Check whether this write can safely bypass validations and callbacks.",
    ),
    (
        "rb.suppression",
        "warning",
        "Explain why the local lint exception is needed.",
    ),
];

/// `PACKS` as Python returns it.
pub fn packs() -> Value {
    let mut m = serde_json::Map::new();
    for (k, v) in PACKS {
        m.insert((*k).into(), json!(v));
    }
    Value::Object(m)
}

/// `RULES` as Python returns it: rule -> [severity, message].
pub fn rules() -> Value {
    let mut m = serde_json::Map::new();
    for (k, s, msg) in RULES {
        m.insert((*k).into(), json!([s, msg]));
    }
    Value::Object(m)
}

fn rule(id: &str) -> Option<(&'static str, &'static str)> {
    RULES.iter().find(|r| r.0 == id).map(|r| (r.1, r.2))
}

/// `pack in PACKS`: an unhashable value raises TypeError.
fn known(pack: &Value) -> Result<Option<&'static str>, Error> {
    match pack {
        Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
        Value::String(s) => Ok(PACKS.iter().map(|p| p.0).find(|p| p == s)),
        _ => Ok(None),
    }
}

pub fn matches(pack: &str, path: &str) -> bool {
    let lower = crate::pylib::text::lower(path);
    suffixes(pack).iter().any(|s| lower.ends_with(s))
        || (pack == "ruby"
            && matches!(
                path.rsplit('/').next().unwrap_or(path),
                "Gemfile" | "Rakefile" | "Guardfile"
            ))
}

/// `shutil.which(name)` on the controller's PATH.
pub fn which(name: &str) -> Option<PathBuf> {
    use std::os::unix::fs::PermissionsExt;
    let path = std::env::var("PATH").unwrap_or_else(|_| "/bin:/usr/bin".into());
    path.split(':').find_map(|dir| {
        let dir = if dir.is_empty() { "." } else { dir };
        let candidate = Path::new(dir).join(name);
        let meta = std::fs::metadata(&candidate).ok()?;
        (meta.is_file() && meta.permissions().mode() & 0o111 != 0).then_some(candidate)
    })
}

/// `_command(pack)`. `root` is the installed package (Python's `ROOT.parent`).
fn command(root: &Path, pack: &str) -> Result<Vec<String>, Error> {
    let engine = root.join("engine");
    let text = |p: PathBuf| p.to_string_lossy().into_owned();
    if pack == "python" {
        // Python runs `sys.executable`, the interpreter serving the engine: the `python3` that
        // `millwright` starts from PATH. A missing interpreter fails like a failed spawn.
        let python = which("python3").map_or_else(|| "python3".into(), text);
        return Ok(vec![
            python,
            "-I".into(),
            "-S".into(),
            "-B".into(),
            text(engine.join("quality_packs.py")),
        ]);
    }
    let tool = if pack == "react" { "node" } else { "ruby" };
    let Some(binary) = which(tool) else {
        return Err(Error::new(
            "pack_unavailable",
            format!("{pack} needs {tool} on the trusted tool path"),
        ));
    };
    if pack == "ruby" {
        return Ok(vec![
            text(binary),
            "--disable=gems,rubyopt".into(),
            text(engine.join("quality_ruby.rb")),
        ]);
    }
    let bundle = root.join("node_modules/@babel/parser/lib/index.js");
    if !bundle.is_file() {
        return Err(Error::new(
            "pack_unavailable",
            "Install the locked Babel parser dependency in the controller",
        ));
    }
    Ok(vec![
        text(binary),
        "--max-old-space-size=384".into(),
        text(engine.join("quality_react.js")),
        text(bundle),
    ])
}

/// The Python exception type an `io::Error` becomes.
fn os_error(e: &std::io::Error) -> &'static str {
    match e.kind() {
        std::io::ErrorKind::NotFound => "FileNotFoundError",
        std::io::ErrorKind::PermissionDenied => "PermissionError",
        _ => "OSError",
    }
}

enum Run {
    Done(i32, Vec<u8>),
    Os(&'static str),
    Timeout,
}

/// A private scratch directory, as `tempfile.TemporaryDirectory()` makes one.
fn scratch() -> std::io::Result<PathBuf> {
    use std::os::unix::fs::DirBuilderExt;
    let base = std::env::var_os("TMPDIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp"));
    for _ in 0..100 {
        let dir = base.join(format!("tmp{}", &mw_store::uid()[..8]));
        match std::fs::DirBuilder::new().mode(0o700).create(&dir) {
            Ok(()) => return Ok(dir),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
    }
    Err(std::io::Error::from(std::io::ErrorKind::AlreadyExists))
}

/// `subprocess.run(command, input=..., capture_output=True, cwd=scratch, env=..., timeout=45)`.
fn execute(command: &[String], input: Vec<u8>) -> Run {
    let dir = match scratch() {
        Ok(d) => d,
        Err(e) => return Run::Os(os_error(&e)),
    };
    let result = (|| {
        // No project paths on import search paths. No app config, credentials, eval or plug-ins.
        let mut child = match Command::new(&command[0])
            .args(&command[1..])
            .current_dir(&dir)
            .env_clear()
            .env("HOME", &dir)
            .env("LANG", "C.UTF-8")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
        {
            Ok(c) => c,
            Err(e) => return Run::Os(os_error(&e)),
        };
        let mut stdin = child.stdin.take();
        let writer = std::thread::spawn(move || {
            if let Some(s) = stdin.as_mut() {
                // Python ignores a closed pipe here, as communicate() does.
                let _ = s.write_all(&input);
            }
        });
        let mut stdout = child.stdout.take();
        let reader = std::thread::spawn(move || {
            let mut out = Vec::new();
            if let Some(s) = stdout.as_mut() {
                let _ = s.read_to_end(&mut out);
            }
            out
        });
        let mut stderr = child.stderr.take();
        let drain = std::thread::spawn(move || {
            let mut sink = Vec::new();
            if let Some(s) = stderr.as_mut() {
                let _ = s.read_to_end(&mut sink);
            }
        });
        let deadline = Instant::now() + Duration::from_secs(45);
        let status = loop {
            match child.try_wait() {
                Ok(Some(status)) => break Some(status),
                Ok(None) if Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(5))
                }
                Ok(None) => break None,
                Err(e) => return Run::Os(os_error(&e)),
            }
        };
        let Some(status) = status else {
            let _ = child.kill();
            let _ = child.wait();
            let _ = (writer.join(), reader.join(), drain.join());
            return Run::Timeout;
        };
        let _ = writer.join();
        let out = reader.join().unwrap_or_default();
        let _ = drain.join();
        use std::os::unix::process::ExitStatusExt;
        let code = status
            .code()
            .unwrap_or_else(|| -status.signal().unwrap_or(0));
        Run::Done(code, out)
    })();
    let _ = std::fs::remove_dir_all(&dir);
    result
}

/// A protocol fault, by the name of the Python exception `_analyze` catches.
fn protocol(pack: &str, name: &str) -> Error {
    Error::new("pack_protocol", format!("{pack}: {name}"))
}

/// `int` from a decoded JSON value, as `type(x) is int` sees it.
fn int(j: &J) -> Option<Result<i64, ()>> {
    match j {
        J::Int(n) => Some(n.as_i64().ok_or(())),
        _ => None,
    }
}

/// Unpack one `for index, rule, line in report["findings"]` row.
fn unpack(item: &J) -> Result<[J; 3], &'static str> {
    let parts: Vec<J> = match item {
        J::List(v) => v.clone(),
        J::Dict(pairs) => {
            let mut keys: Vec<J> = Vec::new();
            for (k, _) in pairs {
                let key = J::Str(k.clone());
                if !keys.contains(&key) {
                    keys.push(key);
                }
            }
            keys
        }
        // Characters of a string (WTF-8, so a lone surrogate counts once). A string's items are
        // strings, which the index check then refuses, so only their number matters here.
        J::Str(s) => vec![J::Null; s.iter().filter(|&&b| b & 0xC0 != 0x80).count()],
        _ => return Err("TypeError"),
    };
    <[J; 3]>::try_from(parts).map_err(|_| "ValueError")
}

/// `_analyze(pack, files)`: the analyzer's tool name and sorted findings.
fn analyze(
    root: &Path,
    pack: &str,
    files: &BTreeMap<String, Vec<u8>>,
) -> Result<(String, Vec<Value>), Error> {
    let command = command(root, pack)?;
    analyze_with(&command, pack, files)
}

/// `_analyze` after `_command`: feed the matching sources to `command` and check its report.
fn analyze_with(
    command: &[String],
    pack: &str,
    files: &BTreeMap<String, Vec<u8>>,
) -> Result<(String, Vec<Value>), Error> {
    let mut inputs: Vec<(String, String)> = Vec::new();
    let mut count = 0usize;
    for (path, content) in files {
        if !matches(pack, path) {
            continue;
        }
        count += content.len();
        require(
            count <= 64 << 20 && content.len() <= 4 << 20 && inputs.len() < 12000,
            "pack_input_limit",
            pack,
        )?;
        let body = content.strip_prefix(b"\xef\xbb\xbf").unwrap_or(content);
        let Ok(source) = std::str::from_utf8(body) else {
            return Err(Error::new(
                "pack_encoding",
                format!("{pack} requires UTF-8 sources"),
            ));
        };
        inputs.push((path.clone(), source.to_string()));
    }
    let payload = Value::Array(inputs.iter().map(|(p, s)| json!([p, s])).collect());
    let input = py::dumps(
        &payload,
        &py::Dumps {
            unicode: true,
            ..py::Dumps::default()
        },
    );
    let (code, stdout) = match execute(command, input.into_bytes()) {
        Run::Done(code, out) => (code, out),
        Run::Os(name) => return Err(Error::new("pack_unavailable", format!("{pack}: {name}"))),
        Run::Timeout => {
            return Err(Error::new(
                "pack_unavailable",
                format!("{pack}: TimeoutExpired"),
            ));
        }
    };
    require(
        code == 0,
        "pack_unavailable",
        &format!("{pack} parser exited {code}"),
    )?;
    let Ok(decoded) = pyjson::decode(&stdout) else {
        return Err(protocol(pack, "UnicodeDecodeError"));
    };
    let Ok(report) = pyjson::loads(&decoded.text, Options::default()) else {
        return Err(protocol(pack, "JSONDecodeError"));
    };
    if decoded.surrogates {
        return Err(Error::new(
            FALLBACK,
            "analyzer output decodes to a lone surrogate",
        ));
    }
    let field = |key: &str| -> Result<J, Error> {
        match &report {
            J::Dict(_) => report
                .get(key)
                .cloned()
                .ok_or_else(|| protocol(pack, "KeyError")),
            _ => Err(protocol(pack, "TypeError")),
        }
    };
    let tool = field("tool")?;
    let Some(tool) = tool.as_str().map(str::to_string) else {
        if matches!(tool, J::Str(_)) {
            return Err(Error::new(
                FALLBACK,
                "analyzer tool name has a lone surrogate",
            ));
        }
        return Err(Error::new("pack_protocol", ""));
    };
    let findings_field = field("findings")?;
    let J::List(rows) = &findings_field else {
        return Err(Error::new("pack_protocol", ""));
    };
    let mut findings: Vec<Value> = Vec::new();
    for item in rows {
        let [index, rule_id, line] = unpack(item).map_err(|name| protocol(pack, name))?;
        let index = match int(&index) {
            Some(Ok(i)) if i >= 0 && (i as usize) < inputs.len() => i as usize,
            _ => return Err(Error::new("pack_protocol", pack)),
        };
        let line = match int(&line) {
            Some(Ok(l)) if l > 0 => l,
            // A line beyond 64 bits stays an exact integer in Python.
            Some(Err(())) if matches!(&line, J::Int(n) if !n.neg) => {
                return Err(Error::new(FALLBACK, "analyzer line beyond 64 bits"));
            }
            _ => return Err(Error::new("pack_protocol", pack)),
        };
        let found = match &rule_id {
            J::List(_) | J::Dict(_) => return Err(protocol(pack, "TypeError")),
            J::Str(_) => rule_id.as_str().and_then(rule),
            _ => None,
        };
        let Some((severity, message)) = found else {
            return Err(protocol(pack, "KeyError"));
        };
        findings.push(json!({
            "rule": rule_id.as_str(), "path": inputs[index].0, "line": line,
            "severity": severity, "message": message,
        }));
    }
    py::sort_by_key(&mut findings, |f| json!([f["path"], f["line"], f["rule"]]));
    Ok((tool, findings))
}

/// `run(pack, files)`: run against immutable relative path/byte inputs. Analyzer faults never
/// become an empty list.
pub fn run(
    root: &Path,
    pack: &Value,
    files: &BTreeMap<String, Vec<u8>>,
) -> Result<Vec<Value>, Error> {
    let name = known(pack)?;
    require(name.is_some(), "unsupported_pack", &py::str(pack))?;
    Ok(analyze(root, name.unwrap_or_default(), files)?.1)
}

/// Every shipped rule must distinguish an original independently runnable contrast.
pub const PAIRS: &[(&str, &str, &str, &str)] = &[
    (
        "py.syntax",
        "main.py",
        "def build(): return 1",
        "def build(: return 1",
    ),
    (
        "py.mutable-default",
        "main.py",
        "def write(out=None): return out",
        "def write(out=[]): return out",
    ),
    (
        "py.dynamic-shell",
        "main.py",
        "import subprocess\nsubprocess.run(['echo', value])",
        "import subprocess\nsubprocess.run(f\"echo {value}\", shell=True)",
    ),
    (
        "py.sql-value",
        "main.py",
        "db.execute(\"select 1 where item = ?\", (item,))",
        "db.execute(f\"select 1 where item = {item}\")",
    ),
    (
        "py.silent-exception",
        "main.py",
        "try: load()\nexcept FileNotFoundError: pass",
        "try: load()\nexcept Exception: pass",
    ),
    (
        "py.suppression",
        "main.py",
        "import api  # noqa: F401 -- public export",
        "import api  # noqa: F401",
    ),
    (
        "ui.syntax",
        "Cell.tsx",
        "const value: number = 7",
        "const value: number = ;",
    ),
    (
        "ui.view-hook",
        "Cell.view.tsx",
        "function Cell({n}:Props){return <b>{n}</b>}",
        "function Cell(){const [n]=React.useState(1);return <b>{n}</b>}",
    ),
    (
        "ui.nested-component",
        "Cell.tsx",
        "const Name=()=> <b/>; function Cell(){return <Name/>}",
        "function Cell(){const Name=()=> <b/>;return <Name/>}",
    ),
    (
        "ui.icon-label",
        "Cell.tsx",
        "const Edit=()=> <button aria-label=\"Edit\"><Icon/></button>",
        "const Edit=()=> <button><Icon/></button>",
    ),
    (
        "ui.raw-color",
        "Cell.tsx",
        "const text=<span style={{color:theme.ink}}/>",
        "const text=<span style={{color:'#151515'}}/>",
    ),
    (
        "ui.native-boundary",
        "Cell.tsx",
        "import {Text} from './ui'",
        "import {Text} from 'react-native'",
    ),
    (
        "ui.fixture-import",
        "Cell.ts",
        "import {items} from './data/items'",
        "import {items} from './fixtures/items'",
    ),
    (
        "ui.suppression",
        "Cell.ts",
        "// @ts-expect-error: legacy package lacks types\ncall()",
        "// @ts-expect-error\ncall()",
    ),
    ("rb.syntax", "entry.rb", "class Entry; end", "class Entry)"),
    (
        "rb.dynamic-send",
        "entry.rb",
        "obj.send(:state)",
        "obj.send(field)",
    ),
    (
        "rb.sql-value",
        "entry.rb",
        "Item.where(\"id = ?\", id)",
        "Item.where(\"id = #{id}\")",
    ),
    (
        "rb.unfiltered-params",
        "entry.rb",
        "params.require(:item).permit(:title)",
        "params.require(:item).permit!",
    ),
    (
        "rb.unscoped-skip",
        "entry.rb",
        "skip_before_action :identify, only: :index",
        "skip_before_action :identify",
    ),
    (
        "rb.direct-write",
        "entry.rb",
        "item.update(state: 1)",
        "item.update_columns(state: 1)",
    ),
    (
        "rb.suppression",
        "entry.rb",
        "# rubocop:disable Metrics/AbcSize -- generated lookup\nlookup()",
        "# rubocop:disable Metrics/AbcSize\nlookup()",
    ),
];

/// `prove(pack)`: analyze clean and defective inputs together, checking the exact rule and severity.
pub fn prove(root: &Path, pack: &Value) -> Result<Value, Error> {
    if matches!(pack, Value::Array(_) | Value::Object(_)) {
        return Err(Error::raised("TypeError"));
    }
    let prefix = match pack.as_str() {
        Some("python") => "py.",
        Some("react") => "ui.",
        Some("ruby") => "rb.",
        _ => return Err(Error::new("unsupported_pack", py::str(pack))),
    };
    let pack = pack.as_str().unwrap_or_default();
    let mut ids: Vec<&str> = RULES
        .iter()
        .map(|r| r.0)
        .filter(|r| r.starts_with(prefix))
        .collect();
    let mut paired: Vec<&str> = PAIRS
        .iter()
        .map(|p| p.0)
        .filter(|r| r.starts_with(prefix))
        .collect();
    ids.sort();
    paired.sort();
    require(!ids.is_empty() && ids == paired, "pack_coverage", pack)?;
    let mut files: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    let mut paths: Vec<(&str, String, String)> = Vec::new();
    for id in &ids {
        let Some(&(_, path, good, bad)) = PAIRS.iter().find(|p| p.0 == *id) else {
            continue;
        };
        let (a, b) = (
            format!("src/{id}/positive/{path}"),
            format!("src/{id}/negative/{path}"),
        );
        files.insert(a.clone(), good.as_bytes().to_vec());
        files.insert(b.clone(), bad.as_bytes().to_vec());
        paths.push((id, a, b));
    }
    let (tool, findings) = analyze(root, pack, &files)?;
    let mut cases = Vec::new();
    for (id, a, b) in paths {
        let benign = findings.iter().filter(|f| f["path"] == json!(a)).count();
        let defective: Vec<Value> = findings
            .iter()
            .filter(|f| f["path"] == json!(b))
            .cloned()
            .collect();
        let rules_seen: Vec<&Value> = defective.iter().map(|f| &f["rule"]).collect();
        require(
            benign == 0 && rules_seen == [&json!(id)],
            "pack_control_failed",
            id,
        )?;
        cases.push(json!({
            "rule": id,
            "good": mw_core::sha256_hex(&files[&a]),
            "bad": mw_core::sha256_hex(&files[&b]),
            "detected": true,
            "clean": true,
            "observed": defective,
        }));
    }
    Ok(json!({"pack": pack, "passed": true, "tool": tool, "cases": cases}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn root() -> PathBuf {
        PathBuf::from(concat!(env!("CARGO_MANIFEST_DIR"), "/../.."))
    }

    /// Vectors recorded from the Python module by `vectors/generate.py`; the analyzers really run.
    #[test]
    fn matches_python_vectors() {
        let cases: Value =
            serde_json::from_str(include_str!("../../vectors/quality_packs.json")).unwrap();
        for case in cases.as_array().unwrap() {
            let args = &case["args"];
            let tool_needed = case["needs"].as_str();
            if tool_needed.is_some_and(|t| which(t).is_none()) {
                continue;
            }
            let got = match case["fn"].as_str().unwrap() {
                "analyze" => {
                    let command: Vec<String> = args["command"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|c| c.as_str().unwrap().to_string())
                        .collect();
                    let files: BTreeMap<String, Vec<u8>> = args["files"]
                        .as_object()
                        .unwrap()
                        .iter()
                        .map(|(k, v)| (k.clone(), v.as_str().unwrap().as_bytes().to_vec()))
                        .collect();
                    analyze_with(&command, "python", &files)
                        .map(|(tool, findings)| json!({"tool": tool, "findings": findings}))
                }
                "run" => {
                    let files: BTreeMap<String, Vec<u8>> = args["files"]
                        .as_object()
                        .unwrap()
                        .iter()
                        .map(|(k, v)| (k.clone(), v.as_str().unwrap().as_bytes().to_vec()))
                        .collect();
                    run(&root(), &args["pack"], &files).map(Value::Array)
                }
                _ => prove(&root(), &args["pack"]),
            };
            let got = match got {
                Ok(v) => json!({"ok": v}),
                Err(e) if e.code == FALLBACK => json!({"fallback": true}),
                Err(e) => json!({"error": e.code, "message": e.text()}),
            };
            let mut want = case["expected"].clone();
            let mut got = got;
            // The interpreter version is the machine's; compare its shape only.
            for v in [&mut want, &mut got] {
                if let Some(t) = v.pointer_mut("/ok/tool") {
                    assert!(!t.as_str().unwrap().is_empty());
                    *t = json!("tool");
                }
            }
            assert_eq!(got, want, "{}", case["name"]);
        }
    }
}
