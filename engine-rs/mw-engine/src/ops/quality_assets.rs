//! `engine/quality_assets.py`: an owner-pinned boundary for archived inputs retained unchanged in
//! Git. Helper only.

use crate::py::value::hashable;
use crate::py::{self};
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, require};
use serde_json::{Map, Value, json};

/// This is not a general ignore file. Scripts, configuration, declarations, docs, controls,
/// executable files and hidden paths cannot be removed from checks.
pub const ARCHIVES: &[&str] = &[
    ".jsonl", ".ndjson", ".parquet", ".mp4", ".webm", ".mov", ".mp3", ".wav", ".flac",
];

fn invalid() -> Error {
    Error::new("invalid_asset_manifest", "")
}

/// Python iteration for `set(x)`: list items, string characters or dict keys.
fn members(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => {
            for x in a {
                hashable(x)?;
            }
            Ok(a.clone())
        }
        Value::String(s) => Ok(s.chars().map(|c| json!(c.to_string())).collect()),
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `PurePosixPath(path).suffix.lower()` for a path whose parts are nonempty and not hidden.
fn suffix(path: &str) -> String {
    let name = path.rsplit('/').next().unwrap_or(path);
    let name = name.trim_start_matches('.');
    match name.rfind('.') {
        Some(i) => name[i..].to_lowercase(),
        None => String::new(),
    }
}

fn object_id(oid: &str) -> bool {
    (oid.len() == 40 || oid.len() == 64)
        && oid
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// `validate(manifest, aliases)`.
pub fn validate(manifest: &Value, aliases: &Value) -> Result<(), Error> {
    let ok = match manifest {
        Value::Object(m) if !m.is_empty() => {
            let allowed = members(aliases)?;
            m.keys()
                .all(|k| allowed.iter().any(|a| py::eq(a, &json!(k))))
                && canonical(manifest)
                    .map_err(|_| Error::raised("ValueError"))?
                    .len()
                    <= 512 * 1024
        }
        _ => false,
    };
    require(ok, "invalid_asset_manifest", "")?;
    for files in manifest.as_object().into_iter().flat_map(|m| m.values()) {
        let Value::Object(files) = files else {
            return Err(invalid());
        };
        require(!files.is_empty(), "invalid_asset_manifest", "")?;
        for (path, oid) in files {
            // str.isprintable() needs Unicode categories beyond ASCII; leave those to Python.
            if !path.is_ascii() {
                return Err(Error::new(FALLBACK, "non-ASCII asset path"));
            }
            let ok = path.bytes().all(|b| (0x20..0x7f).contains(&b))
                && !path.contains('\\')
                && path
                    .split('/')
                    .all(|part| !part.is_empty() && !part.starts_with('.'))
                && ARCHIVES.contains(&suffix(path).as_str())
                && oid.as_str().is_some_and(object_id);
            require(ok, "invalid_asset_manifest", "")?;
        }
    }
    Ok(())
}

/// `summary(manifest)`.
pub fn summary(manifest: &Value) -> Result<Value, Error> {
    let Value::Object(m) = manifest else {
        return Err(Error::raised("AttributeError"));
    };
    let mut out = Map::new();
    for (repo, files) in m {
        let count = match files {
            Value::Object(f) => f.len(),
            Value::Array(a) => a.len(),
            Value::String(s) => py::len(s),
            _ => return Err(Error::raised("TypeError")),
        };
        let sha = digest(files).map_err(|_| Error::raised("ValueError"))?;
        out.insert(repo.clone(), json!({"files": count, "sha256": sha}));
    }
    Ok(Value::Object(out))
}

/// `pinned(mode, kind, oid, expected)`.
pub fn pinned(mode: &[u8], kind: &[u8], oid: &[u8], expected: &Value) -> Result<(), Error> {
    let ok = mode == b"100644" && kind == b"blob" && {
        let oid = std::str::from_utf8(oid).map_err(|_| Error::raised("UnicodeDecodeError"))?;
        py::eq(&json!(oid), expected)
    };
    require(ok, "preserved_asset_changed", "")
}

/// `bytes.split()`: runs of ASCII whitespace separate fields.
fn split_bytes(b: &[u8]) -> Vec<&[u8]> {
    b.split(|c| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0b' | b'\x0c'))
        .filter(|p| !p.is_empty())
        .collect()
}

/// `git(path, *args, binary=True)`: run git in `path` and return its output bytes.
pub type Git<'a> = dyn FnMut(&Value, &[Value]) -> Result<Vec<u8>, Error> + 'a;

/// `verify(path, ref, files, git)`: reject drift before advancing a mirror, without reading any
/// asset bodies. `git(path, args)` runs git there and returns its output bytes (`binary=True`).
pub fn verify(path: &Value, reference: &Value, files: &Value, git: &mut Git) -> Result<(), Error> {
    if !py::truthy(files) {
        return Ok(());
    }
    let Value::Object(files) = files else {
        return Err(Error::new(FALLBACK, "preserved files that are not a dict"));
    };
    let mut missing: Vec<String> = files.keys().cloned().collect();
    let out = git(path, &[json!("ls-tree"), json!("-rz"), reference.clone()])?;
    let mut rows: Vec<&[u8]> = out.split(|b| *b == 0).collect();
    rows.pop();
    for row in rows {
        let Some(tab) = row.iter().position(|b| *b == b'\t') else {
            return Err(Error::raised("ValueError"));
        };
        let (meta, name) = (&row[..tab], &row[tab + 1..]);
        // Git names are bytes: compare them as bytes, so a non-UTF-8 name is simply not a pinned one.
        if let Some(at) = missing.iter().position(|m| m.as_bytes() == name) {
            let parts = split_bytes(meta);
            if parts.len() != 3 {
                return Err(Error::raised("TypeError"));
            }
            let key = missing.remove(at);
            pinned(parts[0], parts[1], parts[2], &files[&key])?;
        }
    }
    require(missing.is_empty(), "preserved_asset_changed", "")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("quality_assets") {
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "validate" => validate(&a[0], &a[1]).map(|()| Value::Null),
                "summary" => summary(&a[0]),
                _ => {
                    let listing = a[3].as_str().unwrap().as_bytes().to_vec();
                    let mut calls = Vec::new();
                    let mut git = |p: &Value, args: &[Value]| {
                        calls.push(json!([p, args]));
                        Ok(listing.clone())
                    };
                    verify(&a[0], &a[1], &a[2], &mut git).map(|()| json!(calls))
                }
            };
            check(&case, got);
        }
    }

    #[test]
    fn manifests_are_bounded() {
        // len(canonical(manifest)) <= 512 KiB, checked before any path.
        let oid = "a".repeat(40);
        let big = json!({"app": {format!("{}.jsonl", "x".repeat(600_000)): oid}});
        assert_eq!(
            validate(&big, &json!(["app"])).unwrap_err().code,
            "invalid_asset_manifest"
        );
        let fits = json!({"app": {format!("{}.jsonl", "x".repeat(500_000)): oid}});
        assert!(validate(&fits, &json!(["app"])).is_ok());
    }
}
