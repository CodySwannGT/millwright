//! Port of `engine/quality_git.py`: read immutable local Git objects without a checkout, project
//! hooks or dependency installation. Helper only: `quality`, `guidance` and `knowledge` use it.
//!
//! A `package.json` whose matched dependency names hold lone surrogates goes to Python (no
//! effect happens in this module besides reading Git objects).

use super::embedded::{os_error, realpath_with};
use super::quality_assets;
use super::quality_inventory::inventory;
use crate::py;
use crate::pylib::json::{self as pyjson, J, Options};
use crate::pylib::re::Regex;
use crate::pylib::text;
use mw_store::{Error, FALLBACK, require};
use serde_json::{Map, Value, json};
use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::process::{Command, Stdio};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

pub static PRIVATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r"(^|/)(?:\.env(?:\..*)?|\.npmrc|\.netrc|credentials(?:\..*)?|.*\.(?:key|pem|p12))$",
    )
});
static DESIGN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(
        r"(^|/)(\.storybook/|design[-_]?system/|design[-_]?tokens?/|tokens\.|.*\.stories\.)",
    )
});
static LIBRARY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"storybook|@mui/|@chakra-ui/|@radix-ui/|design-system"));
static MCP: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(^|[._-])mcp([._-]|$)"));
static API: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:openapi|swagger|asyncapi)(?:[._-].*)?$|\.(?:graphqls?|proto)$")
});

/// `files` as Python's dict: paths in Git's listing order with their bytes.
pub type Files = Vec<(String, Vec<u8>)>;

/// `re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", ref)`.
fn reference(r: &str) -> bool {
    let mut chars = r.chars();
    chars
        .next()
        .is_some_and(|c| c.is_ascii_alphanumeric() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || "_./-".contains(c))
}

/// `bytes.split()`.
fn fields(b: &[u8]) -> Vec<&[u8]> {
    b.split(|c| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0b' | b'\x0c'))
        .filter(|p| !p.is_empty())
        .collect()
}

/// `bytes.strip()`.
fn strip(b: &[u8]) -> &[u8] {
    let space = |c: &u8| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0b' | b'\x0c');
    let start = b.iter().position(|c| !space(c)).unwrap_or(b.len());
    let end = b.iter().rposition(|c| !space(c)).map_or(start, |i| i + 1);
    &b[start..end]
}

/// `int(b"...")` for a Git object size: ASCII digits with optional sign and surrounding space.
fn size(b: &[u8]) -> Result<i64, Error> {
    let t = std::str::from_utf8(strip(b)).map_err(|_| Error::raised("ValueError"))?;
    let digits = t.strip_prefix(['+', '-']).unwrap_or(t);
    let ok = !digits.is_empty()
        && digits.bytes().all(|c| c.is_ascii_digit() || c == b'_')
        && !digits.starts_with('_')
        && !digits.ends_with('_')
        && !digits.contains("__");
    if !ok {
        return Err(Error::raised("ValueError"));
    }
    t.replace('_', "")
        .parse()
        .map_err(|_| Error::new(FALLBACK, "object size beyond 64 bits"))
}

/// `subprocess.run([...], env=env, input=data, timeout=90, capture_output=True)`.
fn run(root: &str, args: &[&str], data: Option<&[u8]>) -> Result<(i32, Vec<u8>), Error> {
    let mut command = Command::new("git");
    command
        .args([
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            root,
        ])
        .args(args)
        .env_clear()
        .env(
            "PATH",
            std::env::var_os("PATH").ok_or_else(|| Error::raised("KeyError"))?,
        )
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_ALLOW_PROTOCOL", "")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("LC_ALL", "C")
        .stdin(if data.is_some() {
            Stdio::piped()
        } else {
            Stdio::inherit()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = command.spawn().map_err(|e| os_error(&e, None))?;
    let writer = match (data, child.stdin.take()) {
        (Some(d), Some(mut pipe)) => {
            let d = d.to_vec();
            Some(std::thread::spawn(move || {
                let _ = pipe.write_all(&d);
            }))
        }
        _ => None,
    };
    let mut out = child.stdout.take().expect("stdout");
    let mut err = child.stderr.take().expect("stderr");
    let reader = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = out.read_to_end(&mut b);
        b
    });
    let drain = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = err.read_to_end(&mut b);
    });
    let deadline = Instant::now() + Duration::from_secs(90);
    let status = loop {
        match child.try_wait().map_err(|e| os_error(&e, None))? {
            Some(status) => break status,
            None if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(Error::raised("TimeoutExpired"));
            }
            None => std::thread::sleep(Duration::from_millis(5)),
        }
    };
    if let Some(w) = writer {
        let _ = w.join();
    }
    let stdout = reader.join().expect("reader");
    let _ = drain.join();
    let code = match status.code() {
        Some(c) => c,
        None => {
            use std::os::unix::process::ExitStatusExt;
            -status.signal().unwrap_or(0)
        }
    };
    Ok((code, stdout))
}

/// `snapshot(root, ref, filenames=..., preserved=...)`: the commit, its text blobs and what was
/// skipped.
pub fn snapshot(
    root: &str,
    reference_name: &str,
    filenames: Option<&[&str]>,
    preserved: Option<&Map<String, Value>>,
) -> Result<(String, Files, Vec<Value>), Error> {
    snapshot_limited(root, reference_name, filenames, preserved, None)
}

/// `snapshot(root, ref, filenames=..., preserved=..., path_limits=...)`: `path_limits` keeps only
/// the listed paths, each up to its byte limit.
pub fn snapshot_limited(
    root: &str,
    reference_name: &str,
    filenames: Option<&[&str]>,
    preserved: Option<&Map<String, Value>>,
    path_limits: Option<&[(&str, i64)]>,
) -> Result<(String, Files, Vec<Value>), Error> {
    let root = realpath_with(root, true)?;
    require(
        root.is_dir() && reference(reference_name),
        "invalid_source",
        "",
    )?;
    let root = root.to_string_lossy().into_owned();
    let read = |args: &[&str], data: Option<&[u8]>| -> Result<Vec<u8>, Error> {
        let (code, out) = run(&root, args, data)?;
        require(code == 0, "quality_source_unavailable", args[0])?;
        Ok(out)
    };
    require(
        read(&["rev-parse", "--show-prefix"], None)? == b"\n",
        "repository_root_required",
        "",
    )?;
    let target = format!("{reference_name}^{{commit}}");
    let rev = read(
        &["rev-parse", "--verify", "--end-of-options", &target],
        None,
    )?;
    let rev = py::decode(strip(&rev))?.to_string();
    let mut entries: Vec<(String, Vec<u8>, i64)> = Vec::new();
    let mut skipped = Vec::new();
    let mut total: i64 = 0;
    let mut count = 0;
    let mut missing: Vec<String> = preserved
        .map(|p| p.keys().cloned().collect())
        .unwrap_or_default();
    let listing = read(&["ls-tree", "-rlz", &rev], None)?;
    let mut rows: Vec<&[u8]> = listing.split(|b| *b == 0).collect();
    rows.pop();
    for row in rows {
        let Some(tab) = row.iter().position(|b| *b == b'\t') else {
            return Err(Error::raised("ValueError"));
        };
        let (attrs, path) = (&row[..tab], &row[tab + 1..]);
        let parts = fields(attrs);
        if parts.len() != 4 {
            return Err(Error::raised("ValueError"));
        }
        let (mode, kind, oid, length) = (parts[0], parts[1], parts[2], parts[3]);
        let Ok(path) = std::str::from_utf8(path).map(str::to_string) else {
            // Git paths are bytes. Keep the original identity outside the text
            // namespace, even when a real filename contains U+FFFD.
            count += 1;
            require(count <= 100_000, "quality_source_budget", "")?;
            let hex: String = path.iter().map(|b| format!("{b:02x}")).collect();
            skipped.push(json!({"path": null, "path_hex": hex, "reason": "non-UTF-8 path"}));
            continue;
        };
        if let Some(at) = missing.iter().position(|m| *m == path) {
            let expected = &preserved.expect("preserved")[&path];
            quality_assets::pinned(mode, kind, oid, expected)?;
            skipped.push(json!({"path": path, "reason": "preserved in Git only"}));
            missing.remove(at);
            continue;
        }
        if !(mode == b"100644" || mode == b"100755") || PRIVATE.is_match(&path) {
            skipped.push(json!({"path": path, "reason": "private path or link"}));
            continue;
        }
        let length = size(length)?;
        total += length;
        count += 1;
        require(
            total <= 512 * 1024 * 1024 && count <= 100_000,
            "quality_source_budget",
            "",
        )?;
        if let Some(limits) = path_limits
            && limits
                .iter()
                .find(|(p, _)| *p == path)
                .is_none_or(|(_, limit)| length > *limit)
        {
            // The caller checks the tree for omitted targets.
            continue;
        }
        if let Some(names) = filenames {
            let name = path.rsplit('/').next().unwrap_or(&path);
            if !names.contains(&name) {
                continue;
            }
        }
        entries.push((path, oid.to_vec(), length));
    }
    require(missing.is_empty(), "preserved_asset_changed", "")?;
    // cat-file uses literal object IDs. No smudge filters, symlink traversal or archive attributes.
    let mut request = Vec::new();
    for (_, oid, _) in &entries {
        request.extend_from_slice(oid);
        request.push(b'\n');
    }
    let buf = read(&["cat-file", "--batch"], Some(&request))?;
    let mut offset = 0usize;
    let mut files = Vec::new();
    for (path, oid, length) in entries {
        let mut header = oid.clone();
        header.extend_from_slice(format!(" blob {length}\n").as_bytes());
        require(
            buf.get(offset..)
                .is_some_and(|rest| rest.starts_with(&header)),
            "quality_object_error",
            "",
        )?;
        offset += header.len();
        let length = usize::try_from(length).map_err(|_| Error::new("quality_object_error", ""))?;
        let body = buf
            .get(offset.min(buf.len())..(offset + length).min(buf.len()))
            .unwrap_or_default()
            .to_vec();
        offset += length + 1;
        if !body.contains(&0) {
            files.push((path, body));
        }
    }
    require(offset == buf.len(), "quality_object_error", "")?;
    Ok((rev, files, skipped))
}

/// `json.loads(body)` for a `package.json`, or `None` where Python raises ValueError.
fn package(body: &[u8]) -> Option<(J, bool)> {
    let decoded = pyjson::decode(body).ok()?;
    let value = pyjson::loads(&decoded.text, Options::default()).ok()?;
    Some((value, decoded.surrogates))
}

/// Return leads for the agent. Presence alone never enables a requirement.
pub fn design_sources(files: &Files) -> Result<Value, Error> {
    let mut signals = Map::new();
    for (path, body) in files {
        if DESIGN.is_match(path) {
            signals.insert(path.clone(), json!("design or component example"));
        } else if path.ends_with("package.json") {
            let Some((pkg, replaced)) = package(body) else {
                continue;
            };
            // `{**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}`: AttributeError
            // and TypeError are ignored as Python's `except` does.
            if !matches!(pkg, J::Dict(_)) {
                continue;
            }
            let mut names: Vec<&Vec<u8>> = Vec::new();
            let mut usable = true;
            for key in ["dependencies", "devDependencies"] {
                match pkg.get(key) {
                    None => {}
                    Some(J::Dict(pairs)) => {
                        for (k, _) in pairs {
                            if !names.contains(&k) {
                                names.push(k);
                            }
                        }
                    }
                    Some(_) => usable = false,
                }
                if !usable {
                    break;
                }
            }
            if !usable {
                continue;
            }
            let mut libs: Vec<String> = Vec::new();
            for raw in names {
                // WTF-8 keys: a lone surrogate (or the stand-in for one) never matches these
                // ASCII patterns, but a match that holds one cannot be returned exactly.
                let name = String::from_utf8_lossy(raw);
                if LIBRARY.is_match(&name) {
                    if std::str::from_utf8(raw).is_err() || (replaced && name.contains('\u{ffff}'))
                    {
                        return Err(Error::new(
                            FALLBACK,
                            "dependency name with a lone surrogate",
                        ));
                    }
                    libs.push(name.into_owned());
                }
            }
            libs.sort();
            if !libs.is_empty() {
                signals.insert(path.clone(), json!(libs));
            }
        }
    }
    Ok(Value::Object(signals))
}

/// Untrusted discovery hints. Never import a tool or follow an inherited instruction.
pub fn agent_sources(files: &Files) -> Value {
    let mut leads = Map::new();
    for (path, _) in files {
        let name = text::lower(path_name(path));
        if name == "skill.md" {
            leads.insert(path.clone(), json!("skill"));
        } else if MCP.is_match(&name) || text::lower(path).contains("/mcp/") {
            leads.insert(path.clone(), json!("mcp"));
        } else if API.is_match(&name) {
            leads.insert(path.clone(), json!("api"));
        }
    }
    Value::Object(leads)
}

/// `Path(path).name` for a relative POSIX path.
fn path_name(path: &str) -> &str {
    path.split('/')
        .rfind(|p| !p.is_empty() && *p != ".")
        .unwrap_or("")
}

pub fn inspect(
    root: &str,
    reference_name: &str,
    preserved: Option<&Map<String, Value>>,
) -> Result<Value, Error> {
    let (rev, files, skipped) = snapshot(root, reference_name, None, preserved)?;
    inspect_snapshot(&rev, &files, &skipped)
}

/// `guidance.inspect(files)`.
fn guidance_inspect(files: &Files) -> Result<Value, Error> {
    super::guidance::inspect(files)
}

pub fn inspect_snapshot(rev: &str, files: &Files, skipped: &[Value]) -> Result<Value, Error> {
    let map: BTreeMap<String, Vec<u8>> = files.iter().cloned().collect();
    let mut out = match inventory(&map) {
        Value::Object(m) => m,
        _ => Map::new(),
    };
    out.insert("revision".into(), json!(rev));
    out.insert("skipped".into(), json!(skipped));
    out.insert("scanned".into(), json!(files.len()));
    out.insert("design_sources".into(), design_sources(files)?);
    out.insert("agent_sources".into(), agent_sources(files));
    out.insert("guidance".into(), guidance_inspect(files)?);
    Ok(Value::Object(out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, unhex, vectors};
    use crate::ops::twin::{Scratch, root, run_python};
    use std::path::Path;

    fn files(v: &Value, hex: bool) -> Files {
        v.as_object()
            .unwrap()
            .iter()
            .map(|(k, t)| {
                let t = t.as_str().unwrap();
                (
                    k.clone(),
                    if hex { unhex(t) } else { t.as_bytes().to_vec() },
                )
            })
            .collect()
    }

    #[test]
    fn matches_python_vectors() {
        for case in vectors("quality_git") {
            let a = &case["args"];
            let hex = case["hex"] == json!(true);
            let got = match case["fn"].as_str().unwrap() {
                "design_sources" => design_sources(&files(&a[0], hex)),
                "agent_sources" => Ok(agent_sources(&files(&a[0], hex))),
                "private" => Ok(json!(PRIVATE.is_match(a[0].as_str().unwrap()))),
                other => panic!("{other}"),
            };
            check(&case, got);
        }
    }

    fn git(dir: &Path, args: &[&str]) {
        let ok = Command::new("git")
            .args([
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "-c",
                "commit.gpgsign=false",
            ])
            .args(args)
            .current_dir(dir)
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .unwrap()
            .success();
        assert!(ok, "git {args:?}");
    }

    /// `snapshot` on a disposable repository, compared with Python's.
    #[test]
    fn snapshot_matches_python() {
        let scratch = Scratch::new("quality-git");
        let repo = scratch.0.join("repo");
        std::fs::create_dir_all(repo.join("src/sub")).unwrap();
        git(&repo, &["init", "-q", "-b", "main"]);
        for (name, body) in [
            ("README.md", b"hello\n".to_vec()),
            ("src/a.py", b"print(1)\n".to_vec()),
            ("src/sub/b.js", b"x".to_vec()),
            ("src/bin.dat", b"a\0b".to_vec()),
            (".env", b"SECRET=1".to_vec()),
            ("data/archive.jsonl", b"{}\n".to_vec()),
            (
                "package.json",
                br#"{"devDependencies": {"storybook": "7"}}"#.to_vec(),
            ),
            ("tools/mcp.json", b"{}".to_vec()),
        ] {
            let path = repo.join(name);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, body).unwrap();
        }
        std::os::unix::fs::symlink("README.md", repo.join("link")).unwrap();
        git(&repo, &["add", "-A"]);
        git(&repo, &["commit", "-q", "-m", "one"]);
        let blob = String::from_utf8(
            Command::new("git")
                .args(["rev-parse", "HEAD:data/archive.jsonl"])
                .current_dir(&repo)
                .output()
                .unwrap()
                .stdout,
        )
        .unwrap()
        .trim()
        .to_string();
        let repo_text = repo.to_str().unwrap().to_string();
        let cases: Vec<Value> = vec![
            json!([repo_text, "HEAD", null, null]),
            json!([repo_text, "main", ["b.js", "package.json"], null]),
            json!([repo_text, "HEAD", null, {"data/archive.jsonl": blob}]),
            json!([repo_text, "HEAD", null, {"data/archive.jsonl": "0".repeat(40)}]),
            json!([repo_text, "HEAD", null, {"missing.jsonl": blob}]),
            json!([repo_text, "-bad", null, null]),
            json!([repo_text, "nope", null, null]),
            json!([format!("{repo_text}/src"), "HEAD", null, null]),
            json!([format!("{repo_text}/absent"), "HEAD", null, null]),
            json!([format!("{repo_text}/README.md"), "HEAD", null, null]),
        ];
        let script = format!(
            r#"
import json, sys
sys.path.insert(0, "engine")
from core import Error
import quality_git
for root, ref, names, preserved in json.loads({cases:?}):
    try:
        rev, files, skipped = quality_git.snapshot(root, ref, filenames=None if names is None else set(names), preserved=preserved)
        out = {{"ok": [rev, [[k, v.hex()] for k, v in files.items()], skipped, quality_git.design_sources(files), quality_git.agent_sources(files)]}}
    except Error as e:
        out = {{"error": e.code, "message": str(e)}}
    except Exception as e:
        out = {{"raised": type(e).__name__}}
    print(json.dumps(out))
"#,
            cases = serde_json::to_string(&cases).unwrap()
        );
        let out = run_python(&["-c", &script], b"", &root());
        let python: Vec<Value> = String::from_utf8(out)
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(python.len(), cases.len());
        for (case, want) in cases.iter().zip(&python) {
            let names: Option<Vec<&str>> = case[2]
                .as_array()
                .map(|a| a.iter().map(|x| x.as_str().unwrap()).collect());
            let got = snapshot(
                case[0].as_str().unwrap(),
                case[1].as_str().unwrap(),
                names.as_deref(),
                case[3].as_object(),
            )
            .and_then(|(rev, files, skipped)| {
                let listed: Vec<Value> = files
                    .iter()
                    .map(|(k, v)| {
                        json!([k, v.iter().map(|b| format!("{b:02x}")).collect::<String>()])
                    })
                    .collect();
                Ok(json!([
                    rev,
                    listed,
                    skipped,
                    design_sources(&files)?,
                    agent_sources(&files)
                ]))
            });
            let got = crate::ops::testkit::outcome(got);
            assert_eq!(got, *want, "{case}");
        }
        assert!(python[0]["ok"][1].as_array().unwrap().len() >= 5);
    }
}
