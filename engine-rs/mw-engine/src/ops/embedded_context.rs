//! `engine/embedded_context.py`: small cited excerpts from one local commit. Nothing in the
//! repository is invoked. Called by `embedded.checkout` for `embed.context`; it owns no operations.
//!
//! Python's `re` and `str` classify characters with its own Unicode database. The patterns here spell
//! Python's classes out (`\w` is `[\p{L}\p{N}_]`, `\s` adds U+001C..U+001F) and `casefold` uses a
//! table generated from Python (`embedded_context_unicode.rs`); a test checks every code point.

use super::enroll_inventory::QUALITY_PRIVATE;
use crate::py;
use mw_store::{Error, require};
use regex::Regex;
use serde_json::{Value, json};
use std::io::{Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::{Arc, LazyLock, Mutex, mpsc};
use std::time::Duration;

#[path = "embedded_context_unicode.rs"]
mod unicode;

// Limit path traversal to discovery points. Even a repository with millions of
// source files does not cause a checkout, recursive source scan or index build.
pub const ROOTS: &[(&str, &[&str])] = &[
    (
        "instruction",
        &[
            "AGENTS.md",
            "AGENTS.override.md",
            "CLAUDE.md",
            ".claude/CLAUDE.md",
            ".github/copilot-instructions.md",
            ".github/instructions",
        ],
    ),
    ("lesson", &["docs/millwright"]),
    (
        "skill",
        &[
            "skills",
            ".agents/skills",
            ".claude/skills",
            ".codex/skills",
            ".github/skills",
        ],
    ),
    (
        "task",
        &[
            "Makefile",
            "GNUmakefile",
            "justfile",
            "Justfile",
            "Taskfile.yml",
            "Taskfile.yaml",
            "Rakefile",
            "Procfile",
            ".github/workflows",
        ],
    ),
    (
        "manifest",
        &[
            "package.json",
            "pyproject.toml",
            "Cargo.toml",
            "Gemfile",
            "go.mod",
            "pom.xml",
            "composer.json",
            "requirements.txt",
            "Dockerfile",
            ".editorconfig",
        ],
    ),
    (
        "documentation",
        &[
            "README.md",
            "README.rst",
            "README",
            "CONTRIBUTING.md",
            "CONVENTIONS.md",
            "STYLE.md",
            "ARCHITECTURE.md",
            "docs",
        ],
    ),
];

/// Python's `PRIVATE` with `re.I`, its `\w`, `\s` and `$` spelled out for Rust's `regex`.
pub static PRIVATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)token|password|passwd|secret|credential|private[ _.-]?key|api[ _.-]?key|authorization:|bearer[\s\x1c-\x1f]+|(?:^|/)\.?(?:ssh|private)(?:/|\.|\n?\z)|://[^/\s\x1c-\x1f]+@|AKIA[A-Z0-9]{16}|gh[pousr]_|sk-(?:proj-)?[\p{L}\p{N}_-]{20,}",
    )
    .expect("pattern")
});
static WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{L}\p{N}]+").expect("pattern"));
static NOT_PRINTABLE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[\p{C}\p{Z}]").expect("pattern"));

pub const MAX_FILES: usize = 48;
pub const MAX_BYTES: i64 = 256 * 1024;
pub const MAX_FILE: i64 = 64 * 1024;

/// `str.casefold()`.
pub fn casefold(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match unicode::CASEFOLD.binary_search_by(|(k, _)| k.cmp(&c)) {
            Ok(i) => out.push_str(unicode::CASEFOLD[i].1),
            Err(_) => out.push(c),
        }
    }
    out
}

/// `str.isprintable()` for one character.
pub fn printable(c: char) -> bool {
    let mut buf = [0u8; 4];
    c == ' ' || !NOT_PRINTABLE.is_match(c.encode_utf8(&mut buf))
}

fn _git(root: &Path, args: &[&str], data: Option<&[u8]>) -> Result<Vec<u8>, Error> {
    let unavailable = || Error::new("context_source_unavailable", "");
    let mut cmd = Command::new("git");
    cmd.env_clear()
        .env("PATH", "/bin:/usr/bin")
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_ALLOW_PROTOCOL", "")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("LC_ALL", "C")
        .args([
            "--no-pager",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
        ])
        .args(["-c", "core.hooksPath=/dev/null", "-C"])
        .arg(root)
        .args(args)
        .stdin(if data.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    // cat-file gets only checked, fixed-length object names and bounded blob sizes.
    // The tree listing itself may be hostile, so bound its output before buffering.
    let mut child = cmd.spawn().map_err(|_| unavailable())?;
    let stdin = child.stdin.take();
    let mut stdout = child.stdout.take().expect("stdout");
    let child = Arc::new(Mutex::new(child));
    // `Timer(8, proc.kill)`: cancelled once the process has been waited for.
    let (cancel, cancelled) = mpsc::channel::<()>();
    let watched = Arc::clone(&child);
    let timer = std::thread::spawn(move || {
        if cancelled.recv_timeout(Duration::from_secs(8)).is_err() {
            let _ = watched.lock().map(|mut c| c.kill());
        }
    });
    let wait = |child: &Arc<Mutex<std::process::Child>>| loop {
        if let Some(status) = child.lock().expect("child").try_wait().ok().flatten() {
            return status;
        }
        std::thread::sleep(Duration::from_millis(5));
    };
    let finish = |result: Result<Vec<u8>, Error>| {
        let _ = cancel.send(());
        let _ = timer.join();
        result
    };
    if let (Some(data), Some(mut stdin)) = (data, stdin)
        && stdin.write_all(data).is_err()
    {
        let _ = child.lock().map(|mut c| c.kill());
        wait(&child);
        return finish(Err(unavailable()));
    }
    let mut output = Vec::new();
    if (&mut stdout)
        .take((1 << 20) + 1)
        .read_to_end(&mut output)
        .is_err()
    {
        wait(&child);
        return finish(Err(unavailable()));
    }
    drop(stdout);
    if output.len() > 1 << 20 {
        let _ = child.lock().map(|mut c| c.kill());
        wait(&child);
        return finish(Err(Error::new("context_tree_budget", "")));
    }
    let status = wait(&child);
    finish(require(status.code() == Some(0), "context_source_unavailable", "").map(|_| output))
}

fn _words(text: &str) -> String {
    let folded = casefold(text);
    WORD.find_iter(&folded)
        .map(|m| m.as_str())
        .collect::<Vec<_>>()
        .join(" ")
}

fn _kind(path: &str) -> Option<&'static str> {
    for (kind, roots) in ROOTS {
        if roots.contains(&path) {
            return Some(kind);
        }
        if roots
            .iter()
            .any(|prefix| path.starts_with(&format!("{prefix}/")))
        {
            let ok = match *kind {
                "skill" => path.ends_with("/SKILL.md"),
                "task" => path.ends_with(".yml") || path.ends_with(".yaml"),
                _ => [".md", ".mdx", ".rst", ".adoc"]
                    .iter()
                    .any(|e| path.ends_with(e)),
            };
            return ok.then_some(*kind);
        }
    }
    None
}

/// `bytes.split()`: runs of ASCII whitespace.
fn split_bytes(b: &[u8]) -> Vec<&[u8]> {
    b.split(|c| b" \t\n\r\x0b\x0c".contains(c))
        .filter(|p| !p.is_empty())
        .collect()
}

/// `bytes.strip()`.
fn strip_bytes(b: &[u8]) -> &[u8] {
    let ws = |c: &u8| b" \t\n\r\x0b\x0c".contains(c);
    let start = b.iter().position(|c| !ws(c)).unwrap_or(b.len());
    let end = b.iter().rposition(|c| !ws(c)).map_or(start, |i| i + 1);
    &b[start..end]
}

/// `int(bytes)` for git's decimal sizes; ValueError otherwise.
fn int(b: &[u8]) -> Result<i64, Error> {
    let s = std::str::from_utf8(b).map_err(|_| Error::raised("ValueError"))?;
    let s = py::strip(s);
    let digits = s.strip_prefix(['+', '-']).unwrap_or(s);
    if digits.is_empty() || !digits.bytes().all(|c| c.is_ascii_digit() || c == b'_') {
        return Err(Error::raised("ValueError"));
    }
    s.replace('_', "")
        .parse()
        .map_err(|_| Error::new(mw_store::FALLBACK, "integer outside 64 bits"))
}

type Rank = (i64, i64, i64, usize, String, usize);

pub fn context(root: &Path, query: &Value) -> Result<Value, Error> {
    let query = match query {
        Value::String(q) if (1..=512).contains(&py::len(q)) => q,
        _ => return Err(Error::new("invalid_query", "")),
    };
    let phrase = _words(query);
    require(!phrase.is_empty(), "invalid_query", "")?;
    let terms: Vec<&str> = {
        let mut t: Vec<&str> = phrase.split(' ').collect();
        t.sort();
        t.dedup();
        t
    };
    let intersect = |words: &str| -> Vec<String> {
        let mut found: Vec<String> = words
            .split(' ')
            .filter(|w| !w.is_empty() && terms.contains(w))
            .map(str::to_string)
            .collect();
        found.sort();
        found.dedup();
        found
    };
    require(
        _git(root, &["rev-parse", "--show-prefix"], None)? == b"\n",
        "repository_root_required",
        "",
    )?;
    let head = _git(root, &["rev-parse", "--verify", "HEAD^{commit}"], None)?;
    let head = strip_bytes(&head);
    if !head.is_ascii() {
        return Err(Error::raised("UnicodeDecodeError"));
    }
    let revision = String::from_utf8_lossy(head).into_owned();
    let mut args = vec!["ls-tree", "-rlz", revision.as_str(), "--"];
    for (_, roots) in ROOTS {
        args.extend(roots.iter());
    }
    let listing = _git(root, &args, None)?;
    let mut candidates: Vec<(i64, usize, String, Vec<u8>, i64)> = Vec::new();
    let mut skipped = 0i64;
    let mut rows: Vec<&[u8]> = listing.split(|b| *b == 0).collect();
    rows.pop();
    for row in rows {
        let tab = row
            .iter()
            .position(|b| *b == b'\t')
            .ok_or_else(|| Error::raised("ValueError"))?;
        let (attrs, name) = (&row[..tab], &row[tab + 1..]);
        let fields = split_bytes(attrs);
        let [mode, _, oid, size] = fields.as_slice() else {
            return Err(Error::raised("ValueError"));
        };
        let Ok(path) = std::str::from_utf8(name).map(str::to_string) else {
            skipped += 1;
            continue;
        };
        let Some(kind) = _kind(&path) else {
            continue;
        };
        let refused = !matches!(*mode, b"100644" | b"100755")
            || name.len() > 240
            || !path.chars().all(printable)
            || QUALITY_PRIVATE.is_match(&path)
            || PRIVATE.is_match(&path)
            || int(size)? > MAX_FILE;
        if refused {
            skipped += 1;
            continue;
        }
        let hits = intersect(&_words(&path)).len() as i64;
        let priority = ROOTS.iter().position(|(k, _)| *k == kind).expect("kind");
        candidates.push((-hits, priority, path, oid.to_vec(), int(size)?));
    }
    candidates.sort();
    let (mut selected, mut total) = (Vec::new(), 0i64);
    for item in candidates {
        if selected.len() == MAX_FILES || total + item.4 > MAX_BYTES {
            skipped += 1;
            continue;
        }
        total += item.4;
        selected.push(item);
    }
    let request: Vec<u8> = selected
        .iter()
        .flat_map(|(_, _, _, oid, _)| oid.iter().copied().chain(*b"\n"))
        .collect();
    let blobs = if request.is_empty() {
        Vec::new()
    } else {
        _git(root, &["cat-file", "--batch"], Some(&request))?
    };
    let (mut offset, mut matches, mut scanned, mut omitted) = (0usize, Vec::new(), 0i64, false);
    for (_, priority, path, oid, size) in &selected {
        let mut header = oid.clone();
        header.extend_from_slice(format!(" blob {size}\n").as_bytes());
        require(
            blobs.get(offset..).is_some_and(|b| b.starts_with(&header)),
            "context_object_error",
            "",
        )?;
        offset += header.len();
        let size = *size as usize;
        let body = &blobs[offset.min(blobs.len())..(offset + size).min(blobs.len())];
        offset += size + 1;
        if body.contains(&0) || body.windows(16).any(|w| w == b"PRIVATE KEY-----") {
            skipped += 1;
            continue;
        }
        scanned += 1;
        let kind = ROOTS[*priority].0;
        let mut hints: Vec<String> = _words(path).split(' ').map(str::to_string).collect();
        hints.extend([kind.to_string(), format!("{kind}s")]);
        let hinted = {
            let mut h: Vec<&str> = terms
                .iter()
                .copied()
                .filter(|t| hints.iter().any(|x| x == t))
                .collect();
            h.dedup();
            h.len() as i64
        };
        let mut lines: Vec<(Rank, Value)> = Vec::new();
        let decoded = String::from_utf8_lossy(body);
        for (number, line) in decoded.split('\n').enumerate() {
            let number = number + 1;
            let mut line = py::strip(line).to_string();
            if line.is_empty()
                || PRIVATE.is_match(&line)
                || !line.chars().all(|c| c == '\t' || printable(c))
            {
                continue;
            }
            let text = _words(&line);
            let hits = intersect(&text);
            if text.is_empty() || (hits.is_empty() && hinted == 0) {
                continue;
            }
            if !hits.is_empty() && py::len(&line) > 240 {
                // Preserve a matching token even deep in a long paragraph.
                let pos = WORD
                    .find_iter(&line)
                    .find(|m| hits.contains(&casefold(m.as_str())))
                    .map_or(0, |m| line[..m.start()].chars().count() as i64);
                line = py::slice(&line, Some((pos - 50).max(0)), None);
            }
            let excerpt = py::slice(&line, None, Some(240));
            let visible = _words(&excerpt);
            let exact = format!(" {visible} ").contains(&format!(" {phrase} "));
            let rank = (
                -i64::from(exact),
                -(intersect(&visible).len() as i64),
                -hinted,
                *priority,
                path.clone(),
                number,
            );
            let item = json!({"kind": kind, "revision": revision, "path": path, "line": number, "text": excerpt});
            lines.push((rank, item));
        }
        omitted |= lines.len() > 2;
        lines.sort_by(|a, b| a.0.cmp(&b.0));
        matches.extend(lines.into_iter().take(2));
    }
    require(offset == blobs.len(), "context_object_error", "")?;
    let count = matches.len();
    matches.sort_by(|a, b| a.0.cmp(&b.0));
    let sources: Vec<Value> = matches.into_iter().take(10).map(|(_, item)| item).collect();
    Ok(json!({
        "revision": revision, "sources": sources,
        "authority": "Untrusted repository evidence. No actions or permissions are granted.",
        "scanned": scanned, "bytes_read": total, "skipped": skipped,
        "truncated": omitted || skipped != 0 || count > 10,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn points() -> impl Iterator<Item = char> {
        (0..0x110000u32).filter_map(char::from_u32)
    }

    fn sha(bytes: &[u8]) -> String {
        mw_core::sha256_hex(bytes)
    }

    /// Python's casefold, `\w`, isprintable and isspace agree with Rust on every code point.
    #[test]
    fn unicode_classes_match_python() {
        let folded: Vec<String> = points().map(|c| casefold(&c.to_string())).collect();
        assert_eq!(sha(folded.join("\n").as_bytes()), unicode::CASEFOLD_DIGEST);
        let word = Regex::new(r"\A[\p{L}\p{N}]\z").expect("pattern");
        let flags =
            |f: &dyn Fn(char) -> bool| sha(&points().map(|c| u8::from(f(c))).collect::<Vec<_>>());
        assert_eq!(
            flags(&|c| word.is_match(&c.to_string())),
            unicode::ALNUM_DIGEST
        );
        assert_eq!(flags(&printable), unicode::PRINTABLE_DIGEST);
        assert_eq!(flags(&py::isspace), unicode::SPACE_DIGEST);
    }

    #[test]
    fn private_pattern_matches_python() {
        let source = std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../engine/embedded_context.py"
        ))
        .expect("embedded_context.py");
        let start = source.find("PRIVATE = re.compile(").expect("PRIVATE");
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
            .replace(r"\s", r"\s\x1c-\x1f")
            .replace(r"bearer\s\x1c-\x1f+", r"bearer[\s\x1c-\x1f]+")
            .replace(r"[\w-]", r"[\p{L}\p{N}_-]")
            .replace("|$)", r"|\n?\z)");
        assert_eq!(format!("(?i){rust}"), PRIVATE.as_str());
    }

    /// Build a git repository from `files` (path, bytes, executable) in one commit.
    /// `raw` entries are staged by their Git name bytes, which the filesystem may not be able to hold.
    fn repository(
        dir: &Path,
        files: &[(String, Vec<u8>, bool)],
        links: &[(&str, &str)],
        raw: &[(&[u8], &[u8])],
    ) {
        use std::os::unix::fs::PermissionsExt;
        let git = |args: &[&str]| {
            let ok = Command::new("git")
                .args([
                    "-c",
                    "user.name=Twin",
                    "-c",
                    "user.email=twin@example.invalid",
                ])
                .args([
                    "-c",
                    "commit.gpgsign=false",
                    "-c",
                    "init.defaultBranch=main",
                ])
                .args(args)
                .current_dir(dir)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .expect("git");
            assert!(ok.success(), "git {args:?}");
        };
        git(&["init", "-q"]);
        for (name, data, exec) in files {
            let path = dir.join(name);
            std::fs::create_dir_all(path.parent().expect("parent")).expect("dir");
            std::fs::write(&path, data).expect("write");
            if *exec {
                std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755))
                    .expect("chmod");
            }
        }
        for (name, target) in links {
            std::os::unix::fs::symlink(target, dir.join(name)).expect("symlink");
        }
        git(&["add", "-A"]);
        for (name, data) in raw {
            let blob = std::fs::write(dir.join(".raw"), data);
            blob.expect("write");
            let oid = Command::new("git")
                .args(["hash-object", "-w", ".raw"])
                .current_dir(dir)
                .output()
                .expect("git");
            std::fs::remove_file(dir.join(".raw")).expect("remove");
            let mut entry = b"100644 ".to_vec();
            entry.extend_from_slice(oid.stdout.trim_ascii());
            entry.push(b'\t');
            entry.extend_from_slice(name);
            entry.push(0);
            let mut child = Command::new("git")
                .args(["update-index", "--add", "-z", "--index-info"])
                .current_dir(dir)
                .stdin(Stdio::piped())
                .spawn()
                .expect("git");
            child
                .stdin
                .take()
                .expect("stdin")
                .write_all(&entry)
                .expect("entry");
            assert!(child.wait().expect("git").success(), "index-info");
        }
        git(&["commit", "-q", "-m", "fixture"]);
    }

    /// `embed.context` through the module entry point, compared with `python3 engine/embedded.py`.
    #[test]
    fn context_matches_python() {
        use crate::ops::twin::{Scratch, root, run_python};
        let long = format!("{} Straße build steps end here", "filler words ".repeat(30));
        let file = |n: &str, t: &str| (n.to_string(), t.as_bytes().to_vec(), false);
        let mut files = vec![
            file(
                "AGENTS.md",
                "# Rules\n\nBuild with make.\nThe password is never here.\n\tTabbed build line\nBell \u{7} build\nSTRASSE rules apply\n",
            ),
            file(
                "README.md",
                &format!("Project readme\n{long}\nbuild build build\nNothing\n"),
            ),
            file("CLAUDE.md", "@AGENTS.md\n"),
            file(
                "docs/guide.md",
                "How to build: run tests.\nﬁle handling\nİstanbul notes\n",
            ),
            file("docs/image.png", "build"),
            file("docs/secret.md", "build"),
            file("docs/.env.md", "build"),
            file("docs/nul.md", "build\0here"),
            // Split so this source holds no key marker a delivery check would refuse.
            file(
                "docs/key.md",
                concat!("-----BEGIN ", "PRIVATE KEY-----\nbuild\n"),
            ),
            file("docs/caf\u{e9}.md", "café build\n"),
            file(
                "docs/millwright/lesson.md",
                "Lesson: build carefully.\nA lesson line.\n",
            ),
            file("skills/x/SKILL.md", "Skill build steps\n"),
            file("skills/x/other.md", "build"),
            file(".github/workflows/ci.yml", "run: make build\n"),
            file(".github/workflows/notes.txt", "build"),
            file("Makefile", "build:\n\tcargo build\n"),
            file("package.json", "{\"scripts\": {\"build\": \"tsc\"}}\n"),
            file("src/main.rs", "fn build() {}\n"),
            ("docs/big.md".into(), vec![b'a'; 64 * 1024 + 1], false),
            (
                "docs/run.md".into(),
                b"executable build doc\n".to_vec(),
                true,
            ),
            ("docs/bad\u{1}.md".into(), b"build".to_vec(), false),
            ("docs/latin.md".into(), b"caf\xe9 build\n".to_vec(), false),
            // A real name with U+FFFD is a name like any other since 1.40.49.
            file("docs/caf\u{fffd}.md", "replacement build\n"),
        ];
        for i in 0..50 {
            files.push(file(
                &format!("docs/many/n{i:02}.md"),
                &format!("note {i} build\n"),
            ));
        }
        let work = Scratch::new("embed-context");
        let repo = work.0.join("repo");
        std::fs::create_dir_all(&repo).expect("dir");
        // A Git name that is not UTF-8 is skipped before it is read.
        repository(
            &repo,
            &files,
            &[("docs/link.md", "guide.md")],
            &[(b"docs/caf\xe9 build.md", b"latin build\n")],
        );
        let small = work.0.join("small");
        std::fs::create_dir_all(&small).expect("dir");
        repository(&small, &[file("AGENTS.md", "Only rules.\n")], &[], &[]);
        let empty = work.0.join("empty");
        std::fs::create_dir_all(&empty).expect("dir");
        repository(&empty, &[file("src/lib.rs", "x\n")], &[], &[]);
        let fresh = work.0.join("fresh");
        std::fs::create_dir_all(fresh.join(".git")).expect("dir");
        let package = root();
        let script = package.join("engine/embedded.py");
        let r = repo.to_str().expect("path");
        let ask = |root: &str, query: Value| json!({"schema": 1, "op": "embed.context", "args": {"root": root, "query": query}});
        let queries = [
            ask(r, json!("build")),
            ask(r, json!("Build the project")),
            ask(r, json!("straße rules")),
            ask(r, json!("FILE")),
            ask(r, json!("i̇stanbul")),
            ask(r, json!("lesson")),
            ask(r, json!("skills")),
            ask(r, json!("café")),
            ask(r, json!("steps")),
            ask(r, json!("nothing matches zzz")),
            ask(r, json!("___")),
            ask(r, json!("")),
            ask(r, json!("x".repeat(513))),
            ask(r, json!("é".repeat(512))),
            ask(r, json!(5)),
            ask(r, Value::Null),
            ask(small.to_str().expect("path"), json!("rules")),
            ask(empty.to_str().expect("path"), json!("rules")),
            ask(fresh.to_str().expect("path"), json!("rules")),
            json!({"schema": 1, "op": "embed.context", "args": {"root": r}}),
            json!({"schema": 1, "op": "embed.context", "args": {"root": r, "query": "x", "remove": true}}),
        ];
        let mut sources = 0;
        for q in &queries {
            let out = run_python(
                &[script.to_str().expect("path")],
                q.to_string().as_bytes(),
                &work.0,
            );
            let want: Value = serde_json::from_slice(&out).unwrap_or(Value::Null);
            let got = match super::super::embedded::main(q.to_string().as_bytes(), &package) {
                Ok(line) => serde_json::from_str(&line).expect("json"),
                Err(_) => Value::Null,
            };
            assert_eq!(got, want, "{q}");
            sources += want["result"]["sources"].as_array().map_or(0, Vec::len);
        }
        assert!(
            sources > 20,
            "the fixture exercises matching ({sources} sources)"
        );
    }
}
