//! `engine/embedded.py`: local checkout integration. Never register these writes as controller
//! operations. `guidance`, `knowledge` and `readiness_inventory` call `inspect`, `charter` and
//! `seed`; the `millwright embed ...` command runs the module's `__main__` (`main` here) on one
//! local checkout. It owns no controller operations.
//!
//! Known limits against Python: a receipt that is not UTF-8, UTF-16 or UTF-32 JSON Rust can read
//! exactly (`NaN`, `Infinity`, lone surrogates, nesting deeper than 128), and a checkout path that
//! is not UTF-8, are reported as `invalid_checkout`/`invalid_receipt` without Python's exact
//! exception text.

use crate::py;
use mw_core::{canonical, digest};
use mw_store::{Error, require};
use serde::de::{DeserializeSeed, Deserializer, Error as _, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Value, json};
use std::collections::BTreeMap;
use std::fs;
use std::io::Write;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};

pub const SKILLS: [&str; 2] = [
    ".agents/skills/millwright/SKILL.md",
    ".claude/skills/millwright/SKILL.md",
];
pub const CLAUDE: [&str; 2] = ["CLAUDE.md", ".claude/CLAUDE.md"];
pub const GUIDES: [&str; 4] = [
    "AGENTS.md",
    "AGENTS.override.md",
    "CLAUDE.md",
    ".claude/CLAUDE.md",
];
pub const RECEIPT: &str = ".agents/millwright.json";
pub const PATHS: [&str; 7] = [
    "AGENTS.md",
    "AGENTS.override.md",
    "CLAUDE.md",
    ".claude/CLAUDE.md",
    ".agents/skills/millwright/SKILL.md",
    ".claude/skills/millwright/SKILL.md",
    RECEIPT,
];
pub const START: &str = "<!-- millwright:begin -->";
pub const END: &str = "<!-- millwright:end -->";

/// A checkout's files by name, as Python's `{name: bytes}`.
pub type Files = BTreeMap<String, Vec<u8>>;
/// Planned contents in Python's insertion order; `None` removes the file.
pub type Changes = Vec<(String, Option<Vec<u8>>)>;

/// A Python OSError from an I/O failure: its class by errno and `str(exc)` with the filename.
pub fn os_error(e: &std::io::Error, filename: Option<&Path>) -> Error {
    use std::io::ErrorKind as K;
    let class = match e.kind() {
        K::NotFound => "FileNotFoundError",
        K::PermissionDenied => "PermissionError",
        K::AlreadyExists => "FileExistsError",
        K::NotADirectory => "NotADirectoryError",
        K::IsADirectory => "IsADirectoryError",
        K::TimedOut => "TimeoutError",
        K::Interrupted => "InterruptedError",
        K::BrokenPipe => "BrokenPipeError",
        _ => "OSError",
    };
    let message = match e.raw_os_error() {
        Some(code) => {
            let text = e.to_string();
            let strerror = text
                .strip_suffix(&format!(" (os error {code})"))
                .unwrap_or(&text)
                .to_string();
            match filename {
                Some(f) => format!(
                    "[Errno {code}] {strerror}: {}",
                    py::repr(&json!(f.to_string_lossy()))
                ),
                None => format!("[Errno {code}] {strerror}"),
            }
        }
        None => e.to_string(),
    };
    Error {
        code: "operation_failed".into(),
        message,
        exception: Some(class.into()),
        next: None,
        checkpoint: None,
        at: None,
    }
}

/// `Path.read_text()`: UTF-8 with universal newlines.
pub(crate) fn read_text(path: &Path) -> Result<String, Error> {
    let bytes = fs::read(path).map_err(|e| os_error(&e, Some(path)))?;
    let text = py::decode(&bytes)?;
    Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
}

pub fn charter(root: &Path) -> Result<String, Error> {
    let source = read_text(&root.join("AGENTS.md"))?;
    let (text, separator) = match source.find("\n## ") {
        Some(i) => (&source[..i], true),
        None => (source.as_str(), false),
    };
    require(
        separator && !py::strip(text).is_empty(),
        "missing_agent_mandate",
        "",
    )?;
    Ok(py::strip(text).to_string())
}

/// `json.loads(bytes)`: Python detects UTF-8 (with or without a BOM), UTF-16 and UTF-32.
pub(crate) fn loads(raw: &[u8]) -> Result<Value, Error> {
    let invalid = || Error::raised("UnicodeDecodeError");
    let units16 = |b: &[u8], be: bool| -> Vec<u16> {
        b.chunks(2)
            .map(|c| {
                let pair = [c[0], *c.get(1).unwrap_or(&0)];
                if be {
                    u16::from_be_bytes(pair)
                } else {
                    u16::from_le_bytes(pair)
                }
            })
            .collect()
    };
    let utf32 = |b: &[u8], be: bool| -> Result<String, Error> {
        require(b.len().is_multiple_of(4), "", "").map_err(|_| invalid())?;
        b.chunks(4)
            .map(|c| {
                let n = [c[0], c[1], c[2], c[3]];
                let n = if be {
                    u32::from_be_bytes(n)
                } else {
                    u32::from_le_bytes(n)
                };
                char::from_u32(n).ok_or_else(invalid)
            })
            .collect()
    };
    let utf16 = |b: &[u8], be: bool| -> Result<String, Error> {
        require(b.len().is_multiple_of(2), "", "").map_err(|_| invalid())?;
        String::from_utf16(&units16(b, be)).map_err(|_| invalid())
    };
    let text = if raw.starts_with(&[0, 0, 0xfe, 0xff]) {
        utf32(&raw[4..], true)?
    } else if raw.starts_with(&[0xff, 0xfe, 0, 0]) {
        utf32(&raw[4..], false)?
    } else if raw.starts_with(&[0xfe, 0xff]) {
        utf16(&raw[2..], true)?
    } else if raw.starts_with(&[0xff, 0xfe]) {
        utf16(&raw[2..], false)?
    } else if let Some(rest) = raw.strip_prefix(b"\xef\xbb\xbf") {
        String::from_utf8(rest.to_vec()).map_err(|_| invalid())?
    } else if raw.len() >= 4 && raw[0] == 0 {
        if raw[1] != 0 {
            utf16(raw, true)?
        } else {
            utf32(raw, true)?
        }
    } else if raw.len() >= 4 && raw[1] == 0 {
        if raw[2] != 0 || raw[3] != 0 {
            utf16(raw, false)?
        } else {
            utf32(raw, false)?
        }
    } else if raw.len() == 2 && raw[0] == 0 {
        utf16(raw, true)?
    } else if raw.len() == 2 && raw[1] == 0 {
        utf16(raw, false)?
    } else {
        String::from_utf8(raw.to_vec()).map_err(|_| invalid())?
    };
    // A BOM left after decoding is an error in Python's json.loads too.
    let mut d = serde_json::Deserializer::from_str(&text);
    let parsed = Unique.deserialize(&mut d).and_then(|v| d.end().map(|()| v));
    parsed.map_err(|e| {
        if e.classify() == serde_json::error::Category::Data && e.to_string().starts_with(DUPLICATE)
        {
            Error::new("invalid_receipt", "")
        } else {
            Error::raised("JSONDecodeError")
        }
    })
}

const DUPLICATE: &str = "duplicate key";

/// `object_pairs_hook=unique`: a repeated key is refused once its object is complete, so a syntax
/// error inside that object is reported first, as in Python.
struct Unique;

impl<'de> DeserializeSeed<'de> for Unique {
    type Value = Value;
    fn deserialize<D: Deserializer<'de>>(self, d: D) -> Result<Value, D::Error> {
        d.deserialize_any(Unique)
    }
}

impl<'de> Visitor<'de> for Unique {
    type Value = Value;
    fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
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
        let mut repeated = false;
        while let Some(k) = map.next_key::<String>()? {
            let v = map.next_value_seed(Unique)?;
            repeated |= m.insert(k, v).is_some();
        }
        if repeated {
            return Err(A::Error::custom(DUPLICATE));
        }
        Ok(Value::Object(m))
    }
}

pub fn owned(files: &Files) -> Result<Map<String, Value>, Error> {
    let Some(raw) = files.get(RECEIPT) else {
        return Ok(Map::new());
    };
    let receipt = loads(raw)?;
    // `type(receipt["schema"]) is int and receipt["schema"] == 1`.
    let ok = receipt.as_object().is_some_and(|m| {
        m.len() == 2
            && m.contains_key("schema")
            && m.contains_key("managed")
            && m["schema"].as_i64() == Some(1)
            && m["managed"].is_object()
    });
    require(ok, "invalid_receipt", "")?;
    let managed = receipt["managed"].as_object().expect("dict").clone();
    // Nothing from a checkout may select new destinations.
    let ok = managed.keys().all(|k| PATHS[..6].contains(&k.as_str()))
        && managed.iter().all(|(path, v)| {
            v.as_object().is_some_and(|e| {
                e.len() == 2
                    && e.contains_key("mode")
                    && e.contains_key("sha256")
                    && (e["mode"] == json!("file")
                        || (e["mode"] == json!("block") && GUIDES.contains(&path.as_str())))
                    && e["sha256"].as_str().is_some_and(|h| {
                        h.len() == 64 && h.bytes().all(|c| b"0123456789abcdef".contains(&c))
                    })
            })
        });
    require(ok, "invalid_receipt", "")?;
    Ok(managed)
}

/// `bytes.strip()`.
fn strip_bytes(b: &[u8]) -> &[u8] {
    let ws = |c: &u8| b" \t\n\r\x0b\x0c".contains(c);
    let start = b.iter().position(|c| !ws(c)).unwrap_or(b.len());
    let end = b.iter().rposition(|c| !ws(c)).map_or(start, |i| i + 1);
    &b[start..end]
}

/// `b.partition(sep)`.
fn partition<'a>(b: &'a [u8], sep: &[u8]) -> (&'a [u8], &'a [u8], &'a [u8]) {
    match b.windows(sep.len()).position(|w| w == sep) {
        Some(i) => (&b[..i], &b[i..i + sep.len()], &b[i + sep.len()..]),
        None => (b, &[], &[]),
    }
}

/// `b.split(sep)` for a non-empty separator.
fn split<'a>(b: &'a [u8], sep: &[u8]) -> Vec<&'a [u8]> {
    let mut parts = Vec::new();
    let mut rest = b;
    loop {
        let (head, found, tail) = partition(rest, sep);
        parts.push(head);
        if found.is_empty() {
            return parts;
        }
        rest = tail;
    }
}

/// `b.count(sub)`: non-overlapping occurrences.
fn count(b: &[u8], sub: &[u8]) -> usize {
    split(b, sub).len() - 1
}

pub fn guide_fragment(name: &str, local: &[u8], want: &[u8]) -> Vec<u8> {
    // An older greenfield checkout can be several additions behind. Preserve
    // its exact leading paragraphs and manage only the missing guidance.
    let mut want = want;
    if name.starts_with("AGENTS.") {
        for paragraph in split(strip_bytes(local), b"\n\n") {
            let (first, separator, rest) = partition(want, b"\n\n");
            if separator.is_empty() || paragraph != first {
                break;
            }
            want = rest;
        }
    }
    [START.as_bytes(), b"\n", want, END.as_bytes()].concat()
}

fn hex(data: &[u8]) -> String {
    mw_core::sha256_hex(data)
}

fn decode(b: &[u8]) -> Result<&str, Error> {
    py::decode(b)
}

/// Render only owned fragments. Keep preceding and following local bytes intact.
pub fn project_files(files: &Files, root: &Path, remove: bool) -> Result<Changes, Error> {
    let previous = owned(files)?;
    let mut managed = Map::new();
    let mut output: Changes = Vec::new();
    let mandate = charter(root)?;
    let skill_path = root.join("skills/millwright/SKILL.md");
    let skill = fs::read(&skill_path).map_err(|e| os_error(&e, Some(&skill_path)))?;
    let mut targets: BTreeMap<&str, Vec<u8>> = SKILLS.iter().map(|n| (*n, skill.clone())).collect();
    targets.insert("AGENTS.md", format!("{mandate}\n").into_bytes());
    if files.contains_key("AGENTS.override.md") {
        targets.insert("AGENTS.override.md", targets["AGENTS.md"].clone());
    }
    // Avoid shadowing a project's existing .claude/CLAUDE.md with a new root file.
    let present: Vec<&str> = CLAUDE
        .iter()
        .copied()
        .filter(|n| files.contains_key(*n))
        .collect();
    for name in if present.is_empty() {
        vec![CLAUDE[0]]
    } else {
        present
    } {
        let text: &[u8] = if name == CLAUDE[0] {
            b"@AGENTS.md\n"
        } else {
            b"@../AGENTS.md\n"
        };
        targets.insert(name, text.to_vec());
    }
    for name in &PATHS[..6] {
        let name = *name;
        let mut before = files.get(name).map(Vec::as_slice);
        let want = targets.get(name).map(Vec::as_slice);
        let entry = previous.get(name);
        if remove && entry.is_none() {
            continue;
        }
        if let (Some(entry), Some(local)) = (entry, before) {
            if entry["mode"] == json!("file") {
                require(
                    json!(hex(local)) == entry["sha256"],
                    "modified_managed_file",
                    name,
                )?;
                if CLAUDE.contains(&name) {
                    require(Some(local) == want, "invalid_receipt", name)?;
                } else if GUIDES.contains(&name) {
                    require(
                        local.starts_with(b"# Rule 1. Don't fight the Bitter Lesson.")
                            && count(local, b"Delegated ownership") > 0,
                        "invalid_receipt",
                        name,
                    )?;
                } else {
                    require(
                        local.starts_with(b"---\nname: millwright\n"),
                        "invalid_receipt",
                        name,
                    )?;
                }
                before = None;
            } else {
                require(
                    GUIDES.contains(&name)
                        && count(local, START.as_bytes()) == 1
                        && count(local, END.as_bytes()) == 1,
                    "modified_managed_block",
                    name,
                )?;
                let (left, start, rest) = partition(local, START.as_bytes());
                let (body, end, right) = partition(rest, END.as_bytes());
                let block = [start, body, end].concat();
                require(
                    !end.is_empty() && json!(hex(&block)) == entry["sha256"],
                    "modified_managed_block",
                    name,
                )?;
                if remove {
                    // Only remove the separator we supplied with this block.
                    let left = left.strip_suffix(b"\n\n").unwrap_or(left);
                    let right = right.strip_prefix(b"\n").unwrap_or(right);
                    output.push((name.into(), Some([left, right].concat())));
                    continue;
                }
                let fragment = guide_fragment(name, left, want.unwrap_or_default());
                output.push((name.into(), Some([left, &fragment, right].concat())));
                managed.insert(
                    name.into(),
                    json!({"mode": "block", "sha256": hex(&fragment)}),
                );
                continue;
            }
        }
        let Some(want) = want.filter(|_| !remove) else {
            output.push((name.into(), None));
            continue;
        };
        let Some(before) = before else {
            output.push((name.into(), Some(want.to_vec())));
            managed.insert(name.into(), json!({"mode": "file", "sha256": hex(want)}));
            continue;
        };
        if SKILLS.contains(&name) {
            require(before == want, "skill_collision", name)?;
            continue;
        }
        let text = decode(before)?;
        require(
            !text.contains(START) && !text.contains(END),
            "unowned_block",
            name,
        )?;
        if CLAUDE.contains(&name) {
            let wanted = py::strip(decode(want)?);
            let relative = format!("@./{}", py::slice(wanted, Some(1), None));
            if py::splitlines(text)
                .iter()
                .any(|line| [wanted, relative.as_str()].contains(&py::strip(line)))
            {
                continue;
            }
        } else if py::strip(text).starts_with(&mandate) {
            continue;
        }
        let fragment = guide_fragment(name, before, want);
        output.push((
            name.into(),
            Some([before, b"\n\n", &fragment, b"\n"].concat()),
        ));
        managed.insert(
            name.into(),
            json!({"mode": "block", "sha256": hex(&fragment)}),
        );
    }
    // Reformatting a receipt leaves the managed bytes unchanged.
    if managed != previous || remove {
        let receipt = if managed.is_empty() {
            None
        } else {
            let options = py::Dumps {
                indent: Some(2),
                sort_keys: true,
                ..py::Dumps::default()
            };
            let text = py::dumps(&json!({"schema": 1, "managed": managed}), &options);
            Some(format!("{text}\n").into_bytes())
        };
        output.push((RECEIPT.into(), receipt));
    }
    Ok(output
        .into_iter()
        .filter(|(k, v)| files.get(k) != v.as_ref())
        .collect())
}

/// Compare the committed integration with the same preview used in a checkout.
pub fn inspect(files: &Files, root: &Path) -> Result<Value, Error> {
    let exc = match project_files(files, root, false).and_then(|e| Ok((e, owned(files)?))) {
        Ok((edits, managed)) => {
            let paths: Vec<&str> = edits.iter().map(|(k, _)| k.as_str()).collect();
            let state = if edits.is_empty() {
                "current"
            } else {
                "update"
            };
            // An initial installation is also a nonempty plan. It is not an upgrade.
            let drift = match (managed.is_empty(), edits.is_empty()) {
                (true, _) => "unmanaged",
                (false, true) => "current",
                (false, false) => "behind",
            };
            let mut after = Map::new();
            for (name, data) in &edits {
                after.insert(
                    name.clone(),
                    data.as_deref().map_or(Value::Null, |d| json!(hex(d))),
                );
            }
            let mut result =
                json!({"state": state, "paths": paths, "drift": drift, "after": after});
            if managed.contains_key("AGENTS.md") && files.contains_key("AGENTS.md") {
                let behind = edits.iter().any(|(k, _)| k == "AGENTS.md");
                result["mandate"] = json!(if behind { "behind" } else { "current" });
            }
            if managed.keys().any(|k| !files.contains_key(k)) {
                result["drift"] = json!("unknown");
                result["reason"] = json!("missing_managed_path");
            } else if !managed.is_empty()
                && edits
                    .iter()
                    .any(|(k, _)| !managed.contains_key(k) && k != RECEIPT)
            {
                result["drift"] = json!("unknown");
                result["reason"] = json!("new_integration_path");
            }
            return Ok(result);
        }
        Err(exc) => exc,
    };
    let reason = if py::is_error(&exc) {
        exc.code.clone()
    } else if py::raised(&exc, "ValueError") || py::raised(&exc, "RecursionError") {
        "invalid_receipt".into()
    } else {
        return Err(exc);
    };
    let mut result = json!({"state": "conflict", "reason": reason, "drift": "unknown"});
    if reason == "modified_managed_block" || reason == "modified_managed_file" {
        let before = files
            .get(&exc.message)
            .ok_or_else(|| Error::raised("KeyError"))?;
        let find = |sub: &[u8]| before.windows(sub.len()).position(|w| w == sub);
        if reason == "modified_managed_block"
            && (count(before, START.as_bytes()) != 1
                || count(before, END.as_bytes()) != 1
                || find(END.as_bytes()) < find(START.as_bytes()))
        {
            return Ok(result);
        }
        result["drift"] = json!("customized");
        result["path"] = json!(exc.message.clone());
        if exc.message == "AGENTS.md" {
            result["mandate"] = json!("customized");
        }
    }
    Ok(result)
}

pub fn read(root: &Path, name: &str) -> Result<Option<Vec<u8>>, Error> {
    let mut path = root.to_path_buf();
    let full = root.join(name);
    let mut info = None;
    for part in Path::new(name).components() {
        path.push(part);
        match fs::symlink_metadata(&path) {
            Ok(m) => info = Some(m),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(os_error(&e, Some(&path))),
        }
        if path != full {
            require(
                info.as_ref().is_some_and(|m| m.is_dir()),
                "unsafe_path",
                name,
            )?;
        }
    }
    let ok = info
        .as_ref()
        .is_some_and(|m| m.file_type().is_file() && m.nlink() == 1 && m.size() <= 1 << 20);
    require(ok, "unsafe_path", name)?;
    fs::read(&path)
        .map(Some)
        .map_err(|e| os_error(&e, Some(&path)))
}

pub fn replace(root: &Path, name: &str, content: Option<&[u8]>, mode: u32) -> Result<(), Error> {
    let path = root.join(name);
    let Some(content) = content else {
        return fs::remove_file(&path).map_err(|e| os_error(&e, Some(&path)));
    };
    let parent = path.parent().expect("parent");
    fs::create_dir_all(parent).map_err(|e| os_error(&e, Some(parent)))?;
    let tmp = parent.join(format!("tmp{}", &mw_store::uid()[..8]));
    let result = (|| -> std::io::Result<()> {
        let mut f = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp)?;
        f.set_permissions(fs::Permissions::from_mode(0o600))?;
        f.write_all(content)?;
        f.flush()?;
        f.set_permissions(fs::Permissions::from_mode(mode))?;
        fs::rename(&tmp, &path)
    })();
    let _ = fs::remove_file(&tmp);
    result.map_err(|e| os_error(&e, Some(&tmp)))
}

/// `except (Error, OSError)`.
fn recoverable(e: &Error) -> bool {
    py::is_error(e) || py::raised(e, "OSError")
}

pub fn apply(root: &Path, files: &Files, changes: &Changes) -> Result<(), Error> {
    let mut written: Vec<(&str, u32)> = Vec::new();
    let attempt = (|| -> Result<(), Error> {
        for (name, content) in changes {
            require(
                read(root, name)? == files.get(name).cloned(),
                "stale_plan",
                name,
            )?;
            let mode = if files.contains_key(name) {
                let path = root.join(name);
                fs::metadata(&path)
                    .map_err(|e| os_error(&e, Some(&path)))?
                    .mode()
                    & 0o777
            } else {
                0o644
            };
            replace(root, name, content.as_deref(), mode)?;
            written.push((name, mode));
        }
        for name in PATHS {
            let expected = match changes.iter().find(|(k, _)| k == name) {
                Some((_, v)) => v.clone(),
                None => files.get(name).cloned(),
            };
            require(read(root, name)? == expected, "readback_failed", name)?;
        }
        Ok(())
    })();
    match attempt {
        Err(exc) if recoverable(&exc) => {
            for (name, mode) in written.iter().rev() {
                let change = changes
                    .iter()
                    .find(|(k, _)| k == name)
                    .and_then(|(_, v)| v.clone());
                if read(root, name)? == change {
                    replace(root, name, files.get(*name).map(Vec::as_slice), *mode)?;
                }
            }
            Err(exc)
        }
        other => other,
    }
}

pub fn seed(path: &Path, root: &Path) -> Result<(), Error> {
    apply(
        path,
        &Files::new(),
        &project_files(&Files::new(), root, false)?,
    )
}

/// `os.path.realpath(path, strict=True)` as Python 3.14 resolves it, with its error filenames.
pub fn realpath(filename: &str) -> Result<PathBuf, Error> {
    realpath_with(filename, true)
}

/// `os.path.realpath(filename, strict=strict)`. Without `strict`, a component that cannot be
/// examined or a symlink loop is kept as it is, as Python does.
pub fn realpath_with(filename: &str, strict: bool) -> Result<PathBuf, Error> {
    let mut rest: Vec<Option<String>> = filename
        .split('/')
        .rev()
        .map(|s| Some(s.to_string()))
        .collect();
    let mut part_count = rest.len();
    let mut path = if filename.starts_with('/') {
        "/".to_string()
    } else {
        let cwd = std::env::current_dir().map_err(|e| os_error(&e, None))?;
        cwd.to_str()
            .ok_or_else(|| Error::raised("UnicodeEncodeError"))?
            .to_string()
    };
    let mut seen: BTreeMap<String, Option<String>> = BTreeMap::new();
    while part_count > 0 {
        let Some(name) = rest.pop().expect("part") else {
            let link = rest.pop().flatten().expect("link");
            seen.insert(link, Some(path.clone()));
            continue;
        };
        part_count -= 1;
        if name.is_empty() || name == "." {
            continue;
        }
        if name == ".." {
            path = match path.rfind('/') {
                Some(0) | None => "/".into(),
                Some(i) => path[..i].to_string(),
            };
            continue;
        }
        let newpath = if path == "/" {
            format!("/{name}")
        } else {
            format!("{path}/{name}")
        };
        let st = match fs::symlink_metadata(&newpath) {
            Ok(st) => st,
            Err(_) if !strict => {
                path = newpath;
                continue;
            }
            Err(e) => return Err(os_error(&e, Some(Path::new(&newpath)))),
        };
        if !st.file_type().is_symlink() {
            if strict && part_count > 0 && !st.is_dir() {
                let e = std::io::Error::from_raw_os_error(20);
                return Err(os_error(&e, Some(Path::new(&newpath))));
            }
            path = newpath;
            continue;
        }
        if let Some(cached) = seen.get(&newpath) {
            match cached {
                Some(resolved) => {
                    path = resolved.clone();
                    continue;
                }
                None if !strict => {
                    path = newpath;
                    continue;
                }
                None => {
                    let eloop = if cfg!(target_os = "linux") { 40 } else { 62 };
                    let e = std::io::Error::from_raw_os_error(eloop);
                    return Err(os_error(&e, Some(Path::new(&newpath))));
                }
            }
        }
        let target = match fs::read_link(&newpath) {
            Ok(target) => target,
            Err(_) if !strict => {
                path = newpath;
                continue;
            }
            Err(e) => return Err(os_error(&e, Some(Path::new(&newpath)))),
        };
        let target = target
            .to_str()
            .ok_or_else(|| Error::raised("UnicodeDecodeError"))?
            .to_string();
        if target.starts_with('/') {
            path = "/".into();
        }
        seen.insert(newpath.clone(), None);
        rest.push(Some(newpath));
        rest.push(None);
        let parts: Vec<Option<String>> = target
            .split('/')
            .rev()
            .map(|s| Some(s.to_string()))
            .collect();
        part_count += parts.len();
        rest.extend(parts);
    }
    Ok(PathBuf::from(path))
}

/// `embedded.checkout(op, args)`. `package` is Millwright's installed root (Python's `ROOT`).
pub fn checkout(op: &Value, args: &Value, package: &Path) -> Result<Value, Error> {
    let op = op.as_str().unwrap_or_default();
    require(
        ["embed.plan", "embed.status", "embed.apply", "embed.context"].contains(&op),
        "unknown_operation",
        "",
    )?;
    let mut allowed = vec!["root"];
    if op == "embed.context" {
        allowed.push("query");
    } else if op != "embed.status" {
        allowed.push("remove");
        if op == "embed.apply" {
            allowed.push("expected");
        }
    }
    // `set(args) <= allowed`, for whatever JSON value `args` is.
    let subset = match args {
        Value::Object(m) => m.keys().all(|k| allowed.contains(&k.as_str())),
        Value::Array(items) => {
            if items.iter().any(|x| x.is_array() || x.is_object()) {
                return Err(Error::raised("TypeError"));
            }
            items
                .iter()
                .all(|x| x.as_str().is_some_and(|k| allowed.contains(&k)))
        }
        Value::String(s) => s.chars().all(|c| allowed.contains(&c.to_string().as_str())),
        _ => return Err(Error::raised("TypeError")),
    };
    require(subset, "invalid_arguments", "")?;
    let a = args
        .as_object()
        .ok_or_else(|| Error::raised("AttributeError"))?;
    let root_arg = a.get("root").cloned().unwrap_or(json!("."));
    let remove_arg = a.get("remove").cloned().unwrap_or(json!(false));
    require(
        root_arg.is_string() && remove_arg.is_boolean(),
        "invalid_arguments",
        "",
    )?;
    let root_text = root_arg.as_str().expect("str");
    require(
        !py::strip(root_text).is_empty(),
        "checkout_root_required",
        "",
    )?;
    let root = realpath(root_text)?;
    let git = root.join(".git");
    let git_link = fs::symlink_metadata(&git).is_ok_and(|m| m.file_type().is_symlink());
    require(
        root.is_dir() && !git_link && (git.is_dir() || git.is_file()),
        "checkout_root_required",
        "",
    )?;
    if op == "embed.context" {
        return super::embedded_context::context(&root, a.get("query").unwrap_or(&Value::Null));
    }
    let mut files = Files::new();
    for name in PATHS {
        if let Some(data) = read(&root, name)? {
            files.insert(name.into(), data);
        }
    }
    let remove = remove_arg == json!(true);
    let changes = project_files(&files, package, remove)?;
    let mut plan: Vec<Value> = changes
        .iter()
        .map(|(name, data)| {
            let action = match data {
                None => "remove",
                Some(_) if files.contains_key(name) => "update",
                Some(_) => "create",
            };
            json!({"path": name, "action": action, "after": data.as_ref().map(|d| hex(d))})
        })
        .collect();
    let root_str = root
        .to_str()
        .ok_or_else(|| Error::raised("UnicodeEncodeError"))?
        .to_string();
    let digests: Map<String, Value> = files
        .iter()
        .map(|(k, v)| (k.clone(), json!(hex(v))))
        .collect();
    let token = digest(&json!([root_str, remove, digests, plan]))
        .map_err(|_| Error::raised("ValueError"))?;
    if op == "embed.apply" {
        require(a.get("expected") == Some(&json!(token)), "stale_plan", "")?;
        apply(&root, &files, &changes)?;
    }
    if op == "embed.plan" {
        for (change, (name, after)) in plan.iter_mut().zip(&changes) {
            if let Some(after) = after {
                let mut text = decode(after)?.to_string();
                if GUIDES.contains(&name.as_str()) && text.contains(START) {
                    let inner = text.split_once(START).map_or("", |(_, r)| r);
                    let inner = inner.split_once(END).map_or(inner, |(l, _)| l);
                    text = py::strip(inner).to_string();
                }
                change["content"] = json!(text);
            }
        }
    }
    let state = if changes.is_empty() || op == "embed.apply" {
        if remove { "removed" } else { "current" }
    } else {
        "changes"
    };
    Ok(json!({
        "state": state, "root": root_str, "changes": plan, "expected": token,
        "applied": op == "embed.apply",
    }))
}

/// The `millwright embed ...` command in the binary: `main`'s line when Rust's answer is exactly
/// Python's, else `Err(code)` before any effect so the caller runs `engine/embedded.py` instead.
/// Rust declines when the request would end in a Python exception other than `OSError` (an
/// uncaught one, or a caught `ValueError`/`RecursionError` whose message Rust does not reproduce),
/// and on any `FALLBACK`. Every such exception is raised before `apply` writes; `apply` itself
/// only fails with `Error` or `OSError`, whose responses are exact.
pub fn serve(input: &[u8], package: &Path) -> Result<String, &'static str> {
    let q: Value = serde_json::from_slice(input).map_err(|_| "malformed")?;
    if named_by_version(&q) {
        return Err("inexact");
    }
    match outcome(&q, package) {
        Err(e) if e.code == mw_store::FALLBACK => Err("inexact"),
        Err(e) if !py::is_error(&e) && !py::raised(&e, "OSError") => Err("exception"),
        outcome => line(outcome).map_err(|_| "exception"),
    }
}

/// Whether the error for this request's root depends on the Python that runs. `realpath` here
/// is 3.13's and later. 3.11 and 3.12 name a relative root as given, and name the component after
/// a file in the middle of the path rather than the file (checked against 3.11, 3.12 and 3.14).
/// A missing component of an absolute root, or a link loop, reads the same in all of them.
fn named_by_version(q: &Value) -> bool {
    let root = match q.get("args").and_then(|a| a.get("root")) {
        Some(Value::String(root)) => root.as_str(),
        Some(_) => return false,
        None => ".",
    };
    if py::strip(root).is_empty() {
        return false;
    }
    match realpath(root) {
        Ok(_) => false,
        Err(e) => !root.starts_with('/') || py::raised(&e, "NotADirectoryError"),
    }
}

/// The module's `__main__`: one JSON request on stdin, one canonical JSON line out.
pub fn main(input: &[u8], package: &Path) -> Result<String, Error> {
    // `json.load(sys.stdin)` sits outside the handled `try`.
    let q: Value = serde_json::from_slice(input).map_err(|_| Error::raised("JSONDecodeError"))?;
    line(outcome(&q, package))
}

/// `checkout(q["op"], q["args"])` after `__main__`'s key check.
fn outcome(q: &Value, package: &Path) -> Result<Value, Error> {
    (|| -> Result<Value, Error> {
        let keys_ok = match &q {
            Value::Object(m) => {
                m.len() == 3 && ["schema", "op", "args"].iter().all(|k| m.contains_key(*k))
            }
            Value::Array(items) => {
                // `set(q)` of a list of strings compares as a set; anything else differs.
                if items.iter().any(|x| x.is_array() || x.is_object()) {
                    return Err(Error::raised("TypeError"));
                }
                let mut names: Vec<&str> = items.iter().filter_map(Value::as_str).collect();
                names.sort();
                names.dedup();
                names == ["args", "op", "schema"] && items.iter().all(Value::is_string)
            }
            Value::String(_) => false,
            _ => return Err(Error::raised("TypeError")),
        };
        require(keys_ok, "invalid_arguments", "")?;
        let q = q.as_object().ok_or_else(|| Error::raised("TypeError"))?;
        checkout(&q["op"], &q["args"], package)
    })()
}

/// `__main__`'s printed line for an outcome; `Err` for an exception it does not catch.
fn line(outcome: Result<Value, Error>) -> Result<String, Error> {
    let line = match outcome {
        Ok(result) => json!({"schema": 1, "ok": true, "reason": "ok", "result": result}),
        Err(exc) => {
            let handled = py::is_error(&exc)
                || ["OSError", "ValueError", "RecursionError"]
                    .iter()
                    .any(|c| py::raised(&exc, c));
            if !handled {
                return Err(exc);
            }
            let reason = if py::is_error(&exc) {
                exc.code.clone()
            } else {
                "invalid_checkout".into()
            };
            json!({"schema": 1, "ok": false, "reason": reason, "message": exc.text(),
                   "next": "Review the checkout and run embed plan again."})
        }
    };
    canonical(&line).map_err(|_| Error::raised("ValueError"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{Scratch, root, run_python};

    const MANDATE: &str = "# Rule 1. Don't fight the Bitter Lesson.\r\n\r\nFirst paragraph.\n\nDelegated ownership here.\n\n## Section\n\nrest\n";
    const SKILL: &str = "---\nname: millwright\n---\nbody\n";

    fn package() -> Scratch {
        let dir = Scratch::new("embed-package");
        fs::create_dir_all(dir.0.join("skills/millwright")).expect("dir");
        fs::write(dir.0.join("AGENTS.md"), MANDATE).expect("write");
        fs::write(dir.0.join("skills/millwright/SKILL.md"), SKILL).expect("write");
        dir
    }

    /// How a root that cannot be resolved is named depends on the Python version (3.11 and 3.12
    /// name a relative one as given), so Rust leaves it to the Python that runs.
    #[test]
    fn an_unresolvable_root_is_left_to_python() {
        let pkg = package();
        let file = pkg.0.join("AGENTS.md");
        let ask = |root: &str| {
            let q = json!({"schema": 1, "op": "embed.status", "args": {"root": root}});
            serve(&serde_json::to_vec(&q).expect("json"), &pkg.0)
        };
        let below = file.join("below");
        for root in ["missing-root-of-this-test", below.to_str().expect("path")] {
            assert_eq!(ask(root), Err("inexact"), "{root}");
        }
        // The same in every version: Rust answers.
        let missing = pkg.0.join("missing/x");
        let answer: Value =
            serde_json::from_str(&ask(missing.to_str().expect("path")).expect("served"))
                .expect("json");
        assert_eq!(answer["reason"], json!("invalid_checkout"));
    }

    fn hexed(files: &Files) -> Value {
        Value::Object(
            files
                .iter()
                .map(|(k, v)| (k.clone(), json!(hex_bytes(v))))
                .collect(),
        )
    }

    fn hex_bytes(b: &[u8]) -> String {
        b.iter().map(|x| format!("{x:02x}")).collect()
    }

    fn shown(r: Result<Changes, Error>) -> Value {
        match r {
            Ok(changes) => {
                json!({"ok": changes.iter().map(|(k, v)| json!([k, v.as_ref().map(|b| hex_bytes(b))])).collect::<Vec<_>>()})
            }
            Err(e) => match e.exception {
                Some(name) => json!({"exception": name}),
                None => json!({"error": e.code, "message": e.text()}),
            },
        }
    }

    fn applied(files: &Files, changes: &Changes) -> Files {
        let mut out = files.clone();
        for (k, v) in changes {
            match v {
                Some(v) => out.insert(k.clone(), v.clone()),
                None => out.remove(k),
            };
        }
        out
    }

    fn without(files: &Files, name: &str) -> Files {
        let mut out = files.clone();
        out.remove(name);
        out
    }

    /// A receipt changed through `edit`, written as `json.dumps(..., indent=2, sort_keys=True)`.
    fn receipt_with(receipt: &[u8], edit: impl Fn(&mut Value)) -> Vec<u8> {
        let mut r: Value = serde_json::from_slice(receipt).expect("receipt");
        edit(&mut r);
        let options = py::Dumps {
            indent: Some(2),
            sort_keys: true,
            ..py::Dumps::default()
        };
        format!("{}\n", py::dumps(&r, &options)).into_bytes()
    }

    /// The managed block's markers in reverse order.
    fn swap_markers(data: &[u8]) -> Vec<u8> {
        String::from_utf8(data.to_vec())
            .expect("utf-8")
            .replace(START, "<!-- tmp -->")
            .replace(END, START)
            .replace("<!-- tmp -->", END)
            .into_bytes()
    }

    fn with(files: &Files, name: &str, data: &[u8]) -> Files {
        let mut out = files.clone();
        out.insert(name.into(), data.to_vec());
        out
    }

    /// `project_files` and `inspect` over synthetic checkouts, compared with Python.
    #[test]
    fn project_files_match_python() {
        let pkg = package();
        let empty = Files::new();
        let seeded = applied(&empty, &project_files(&empty, &pkg.0, false).expect("seed"));
        let local = with(&empty, "AGENTS.md", b"# Local\n\nOwn words.\n");
        let blocked = applied(
            &local,
            &project_files(&local, &pkg.0, false).expect("block"),
        );
        let mut tampered = blocked.clone();
        let text = String::from_utf8(tampered["AGENTS.md"].clone()).expect("utf-8");
        tampered.insert(
            "AGENTS.md".into(),
            text.replace("First paragraph.", "Changed.").into_bytes(),
        );
        let receipt = seeded[RECEIPT].clone();
        let utf16: Vec<u8> = [0xff, 0xfe]
            .into_iter()
            .chain(
                String::from_utf8(receipt.clone())
                    .expect("utf-8")
                    .encode_utf16()
                    .flat_map(u16::to_le_bytes),
            )
            .collect();
        let cases: Vec<(Files, bool)> = vec![
            (empty.clone(), false),
            (empty.clone(), true),
            (seeded.clone(), false),
            (seeded.clone(), true),
            (with(&seeded, "AGENTS.md", b"# Rule 1. Don't fight the Bitter Lesson.\nmine"), false),
            (with(&seeded, "CLAUDE.md", b"@AGENTS.md\nmore\n"), false),
            (local.clone(), false),
            (blocked.clone(), false),
            (blocked.clone(), true),
            (tampered, false),
            (with(&empty, "AGENTS.md", b"\n# Rule 1. Don't fight the Bitter Lesson.\n\nFirst paragraph.\n\nDelegated ownership here.\n\nextra"), false),
            (with(&empty, "AGENTS.md", b"# Rule 1. Don't fight the Bitter Lesson.\n\nFirst paragraph.\n"), false),
            (with(&empty, "CLAUDE.md", b"intro\n  @./AGENTS.md  \n"), false),
            (with(&empty, "CLAUDE.md", b"intro\n@AGENTS.md"), false),
            (with(&empty, "CLAUDE.md", b"intro only"), false),
            (with(&empty, ".claude/CLAUDE.md", b"@../AGENTS.md\n"), false),
            (with(&with(&empty, ".claude/CLAUDE.md", b"x"), "CLAUDE.md", b"y"), false),
            (with(&empty, "AGENTS.override.md", b"override\n"), false),
            (with(&empty, ".agents/skills/millwright/SKILL.md", b"other"), false),
            (with(&empty, ".claude/skills/millwright/SKILL.md", SKILL.as_bytes()), false),
            (with(&empty, "AGENTS.md", b"x <!-- millwright:begin --> y"), false),
            (with(&empty, "AGENTS.md", b"\xff\xfe bad"), false),
            (with(&seeded, RECEIPT, b"{"), false),
            (with(&seeded, RECEIPT, b"[]"), false),
            (with(&seeded, RECEIPT, br#"{"schema": 2, "managed": {}}"#), false),
            (with(&seeded, RECEIPT, br#"{"schema": 1.0, "managed": {}}"#), false),
            (with(&seeded, RECEIPT, br#"{"schema": true, "managed": {}}"#), false),
            (with(&seeded, RECEIPT, br#"{"schema": 1, "managed": {"README.md": {"mode": "file", "sha256": "x"}}}"#), false),
            (with(&seeded, RECEIPT, br#"{"schema": 1, "managed": {"AGENTS.md": {"mode": "copy", "sha256": "x"}}}"#), false),
            (with(&seeded, RECEIPT, &[b"\xef\xbb\xbf", &receipt[..]].concat()), false),
            (with(&seeded, RECEIPT, &utf16), false),
            (with(&seeded, RECEIPT, b"\x00{"), false),
            // #249: repeated keys, exact integer schema, hex digests, block mode only for guides.
            (with(&seeded, RECEIPT, br#"{"schema": 1, "schema": 1, "managed": {}}"#), false),
            (with(&seeded, RECEIPT, br#"{"schema": 1, "managed": {"AGENTS.md": {"mode": "file", "mode": "file", "sha256": "x"}}}"#), false),
            (with(&seeded, RECEIPT, br#"{"schema": 1, "schema": 1, "managed": {}"#), false),
            (with(&seeded, RECEIPT, br#"{"schema": 1, "schema": 1} x"#), false),
            (with(&seeded, RECEIPT, br#"{"x": {"a": 1, "a": 2}, "y": }"#), false),
            (with(&seeded, RECEIPT, br#"[{"a": 1, "a": 2}, {"b": 1, "b": 2}"#), false),
            (with(&seeded, RECEIPT, &receipt_with(&receipt, |r| r["managed"]["CLAUDE.md"]["sha256"] = json!(r["managed"]["CLAUDE.md"]["sha256"].as_str().unwrap().to_uppercase()))), false),
            (with(&seeded, RECEIPT, &receipt_with(&receipt, |r| r["managed"]["CLAUDE.md"]["sha256"] = json!("ab"))), false),
            (with(&seeded, RECEIPT, &receipt_with(&receipt, |r| r["managed"]["CLAUDE.md"]["sha256"] = json!("g".repeat(64)))), false),
            (with(&seeded, RECEIPT, &receipt_with(&receipt, |r| r["managed"]["CLAUDE.md"]["sha256"] = json!(7))), false),
            (with(&seeded, RECEIPT, &receipt_with(&receipt, |r| r["managed"][SKILLS[1]]["mode"] = json!("block"))), false),
            (with(&seeded, RECEIPT, &receipt_with(&receipt, |r| r["managed"]["CLAUDE.md"]["mode"] = json!("block"))), false),
            (with(&seeded, RECEIPT, &receipt_with(&receipt, |r| r["schema"] = json!(1.0))), false),
            (with(&seeded, RECEIPT, &serde_json::to_vec(&serde_json::from_slice::<Value>(&receipt).unwrap()).unwrap()), false),
            (with(&seeded, RECEIPT, &serde_json::to_vec(&serde_json::from_slice::<Value>(&receipt).unwrap()).unwrap()), true),
            (without(&seeded, "AGENTS.md"), false),
            (without(&seeded, "CLAUDE.md"), false),
            (with(&seeded, "AGENTS.override.md", b"Unmanaged override"), false),
            (with(&blocked, RECEIPT, &serde_json::to_vec(&serde_json::from_slice::<Value>(&blocked[RECEIPT]).unwrap()).unwrap()), false),
            (with(&blocked, "AGENTS.md", &swap_markers(&blocked["AGENTS.md"])), false),
            (with(&blocked, "AGENTS.md", &[&blocked["AGENTS.md"][..], b"\n<!-- millwright:end -->"].concat()), false),
            (with(&blocked, "AGENTS.md", &String::from_utf8(blocked["AGENTS.md"].clone()).unwrap().replace("<!-- millwright:end -->", "").into_bytes()), false),
            (with(&blocked, "AGENTS.md", &[&blocked["AGENTS.md"][..], b"\nLocal addition.\n"].concat()), false),
            (with(&seeded, "CLAUDE.md", b"@AGENTS.md\n\nmore\n"), false),
            (with(&seeded, SKILLS[0], b"---\nname: millwright\nchanged\n"), false),
        ];
        let input = json!(
            cases
                .iter()
                .map(|(f, r)| json!([hexed(f), r]))
                .collect::<Vec<_>>()
        );
        let code = r#"
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import embedded
from core import Error
root = Path(sys.argv[2])
for files, remove in json.loads(sys.stdin.read()):
    files = {k: bytes.fromhex(v) for k, v in files.items()}
    try:
        out = embedded.project_files(files, root, remove)
        print(json.dumps({"ok": [[k, None if v is None else v.hex()] for k, v in out.items()]}))
    except Error as e:
        print(json.dumps({"error": e.code, "message": str(e)}))
    except Exception as e:
        print(json.dumps({"exception": type(e).__name__}))
    print(json.dumps(embedded.inspect(files, root)))
"#;
        let engine = root().join("engine");
        let out = run_python(
            &[
                "-c",
                code,
                engine.to_str().expect("path"),
                pkg.0.to_str().expect("path"),
            ],
            input.to_string().as_bytes(),
            &pkg.0,
        );
        let lines: Vec<Value> = String::from_utf8(out)
            .expect("utf-8")
            .lines()
            .map(|l| serde_json::from_str(l).expect("json"))
            .collect();
        assert_eq!(lines.len(), cases.len() * 2);
        for (i, (files, remove)) in cases.iter().enumerate() {
            let got = shown(project_files(files, &pkg.0, *remove));
            assert_eq!(got, lines[2 * i], "case {i}");
            assert_eq!(
                inspect(files, &pkg.0).expect("inspect"),
                lines[2 * i + 1],
                "inspect {i}"
            );
        }
        // Writing the planned files into a new folder reads back as current.
        let target = Scratch::new("embed-seed");
        seed(&target.0, &pkg.0).expect("seed");
        let mut files = Files::new();
        for name in PATHS {
            if let Some(data) = read(&target.0, name).expect("read") {
                files.insert(name.into(), data);
            }
        }
        assert_eq!(files, seeded);
    }

    /// Every entry under `dir`: its mode and, for a file, its bytes.
    fn snapshot(dir: &Path) -> BTreeMap<String, (u32, Option<Vec<u8>>)> {
        let mut out = BTreeMap::new();
        let mut stack = vec![dir.to_path_buf()];
        while let Some(d) = stack.pop() {
            for entry in fs::read_dir(&d).expect("dir") {
                let path = entry.expect("entry").path();
                let meta = fs::symlink_metadata(&path).expect("meta");
                let name = path
                    .strip_prefix(dir)
                    .expect("prefix")
                    .to_string_lossy()
                    .into_owned();
                if meta.is_dir() {
                    out.insert(name, (meta.mode() & 0o7777, None));
                    stack.push(path);
                } else {
                    out.insert(
                        name,
                        (meta.mode() & 0o7777, Some(fs::read(&path).expect("read"))),
                    );
                }
            }
        }
        out
    }

    fn restore(dir: &Path, state: &BTreeMap<String, (u32, Option<Vec<u8>>)>) {
        fs::remove_dir_all(dir).expect("reset");
        fs::create_dir_all(dir).expect("reset");
        for (name, (_, data)) in state {
            let path = dir.join(name);
            match data {
                None => fs::create_dir_all(&path).expect("dir"),
                Some(data) => {
                    fs::create_dir_all(path.parent().expect("parent")).expect("dir");
                    fs::write(&path, data).expect("write");
                }
            }
        }
        // Modes last, deepest first, so a read-only folder does not block its own contents.
        for (name, (mode, _)) in state.iter().rev() {
            fs::set_permissions(dir.join(name), fs::Permissions::from_mode(*mode)).expect("chmod");
        }
    }

    /// The `millwright embed` entry point on real folders, compared with `python3 engine/embedded.py`.
    #[test]
    fn checkout_matches_python() {
        let package = root();
        let script = package.join("engine/embedded.py");
        let work = Scratch::new("embed-checkout");
        let repo = work.0.join("repo");
        fs::create_dir_all(repo.join(".git")).expect("git");
        fs::write(repo.join("AGENTS.md"), "# Team\n\nOur rules.\n").expect("write");
        fs::write(repo.join("CLAUDE.md"), "@AGENTS.md\n").expect("write");
        fs::set_permissions(repo.join("AGENTS.md"), fs::Permissions::from_mode(0o640))
            .expect("chmod");
        let link = work.0.join("link");
        std::os::unix::fs::symlink(&repo, &link).expect("symlink");
        let bare = work.0.join("bare");
        fs::create_dir_all(&bare).expect("dir");
        let r = repo.to_str().expect("path");
        // An unhandled exception prints nothing on Python's standard output: `Null` on both sides.
        let python = |q: &Value| -> Value {
            let out = run_python(
                &[script.to_str().expect("path")],
                q.to_string().as_bytes(),
                &work.0,
            );
            serde_json::from_slice(&out).unwrap_or(Value::Null)
        };
        let rust = |q: &Value| -> Value {
            match main(q.to_string().as_bytes(), &package) {
                Ok(line) => serde_json::from_str(&line).expect("rust json"),
                Err(_) => Value::Null,
            }
        };
        let ask = |op: &str, args: Value| json!({"schema": 1, "op": op, "args": args});
        let reads = [
            ask("embed.status", json!({"root": r})),
            ask("embed.plan", json!({"root": r})),
            ask("embed.plan", json!({"root": link.to_str().expect("path")})),
            ask("embed.plan", json!({"root": format!("{r}/../repo/./")})),
            ask("embed.plan", json!({"root": r, "remove": true})),
            ask("embed.plan", json!({"root": bare.to_str().expect("path")})),
            ask(
                "embed.plan",
                json!({"root": work.0.join("missing/x").to_str().expect("path")}),
            ),
            ask(
                "embed.plan",
                json!({"root": repo.join("AGENTS.md/x").to_str().expect("path")}),
            ),
            ask("embed.plan", json!({"root": "  "})),
            ask("embed.plan", json!({"root": r, "query": "x"})),
            ask("embed.plan", json!({"root": r, "remove": 1})),
            ask("embed.plan", json!({"root": 5})),
            ask("embed.plan", json!(["root"])),
            ask("embed.plan", json!("zz")),
            ask("embed.status", json!({"root": r, "remove": false})),
            ask("embed.delete", json!({"root": r})),
            ask("embed.apply", json!({"root": r, "expected": "nope"})),
            json!({"schema": 1, "op": "embed.plan"}),
            json!({"schema": 1, "op": "embed.plan", "args": {}, "extra": 1}),
        ];
        assert_eq!(python(&reads[1])["result"]["state"], json!("changes"));
        for q in &reads {
            if named_by_version(q) {
                // Left to the Python that runs, whose version decides the message.
                assert_eq!(
                    serve(q.to_string().as_bytes(), &package),
                    Err("inexact"),
                    "{q}"
                );
                continue;
            }
            assert_eq!(rust(q), python(q), "{q}");
        }
        // Apply, then remove: the same responses and the same files and modes.
        let original = snapshot(&repo);
        for remove in [false, true] {
            let plan = python(&ask("embed.plan", json!({"root": r, "remove": remove})));
            let expected = plan["result"]["expected"].clone();
            let q = ask(
                "embed.apply",
                json!({"root": r, "remove": remove, "expected": expected}),
            );
            let before = snapshot(&repo);
            let want = python(&q);
            let after_python = snapshot(&repo);
            restore(&repo, &before);
            assert_eq!(snapshot(&repo), before, "restored");
            assert_eq!(rust(&q), want, "{q}");
            assert_eq!(snapshot(&repo), after_python, "files after {q}");
        }
        restore(&repo, &original);
        // A symlinked .git is not a checkout.
        fs::remove_dir_all(repo.join(".git")).expect("git");
        std::os::unix::fs::symlink(&bare, repo.join(".git")).expect("symlink");
        let q = ask("embed.status", json!({"root": r}));
        assert_eq!(rust(&q), python(&q));
    }
}
