//! Port of `engine/review_protocol.py`: one bounded document for an isolated reviewer, and the
//! check of the reviewer's signed answer. No execution, identity or policy from the diff.

use crate::py::{self, value};
use crate::pylib::{printable::isprintable, text};
use mw_store::{Error, require};
use serde_json::{Map, Value, json};

pub const OPERATION: &str = "millwright.code-review";
pub const EFFORTS: [&str; 3] = ["low", "medium", "high"];
pub const ERROR: &str = "invalid_code_review";

fn canonical(v: &Value) -> Result<String, Error> {
    mw_core::canonical(v).map_err(|_| Error::raised("ValueError"))
}

fn digest(v: &Value) -> Result<String, Error> {
    mw_core::digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `packet(scope, rules, diffs)`: the scope bound to every file's digest and to the rules.
pub fn packet(scope: &Value, rules: &Value, diffs: &Value) -> Result<Value, Error> {
    let Value::Object(files_in) = diffs else {
        return Err(Error::raised("AttributeError"));
    };
    let mut files = Map::new();
    for (path, text) in files_in {
        let Value::String(text) = text else {
            return Err(Error::raised("AttributeError"));
        };
        files.insert(path.clone(), json!(mw_core::sha256_hex(text.as_bytes())));
    }
    let Value::Object(_) = scope else {
        return Err(Error::new(mw_store::FALLBACK, "scope is not a dict"));
    };
    let bound = py::merge(scope, json!({"files": files, "rules": digest(rules)?}));
    let result =
        json!({"scope": bound, "request": digest(&bound)?, "rules": rules, "diffs": diffs});
    // canonical() escapes every non-ASCII character, so its length in characters is its length in bytes.
    require(
        !files_in.is_empty() && files_in.len() <= 256 && canonical(&result)?.len() <= 1 << 20,
        "review_size_limit",
        "",
    )?;
    Ok(result)
}

/// `re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", reference)`.
fn reference_ok(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= 200
        && b[0].is_ascii_alphanumeric()
        && b[1..]
            .iter()
            .all(|c| c.is_ascii_alphanumeric() || b"._:/-".contains(c))
}

fn at<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    value::getitem(d, key)
}

/// `validate(packet, data)`: never expand an overall result, comment count or changed-file list into
/// review coverage.
pub fn validate(packet: &Value, data: &Value) -> Result<(), Error> {
    let scope = at(packet, "scope")?;
    const KEYS: [&str; 8] = [
        "request",
        "provider",
        "effort",
        "pins",
        "coverage",
        "verdict",
        "findings",
        "reference",
    ];
    let shaped = data
        .as_object()
        .is_some_and(|m| m.len() == KEYS.len() && KEYS.iter().all(|k| m.contains_key(*k)));
    require(shaped, ERROR, "")?;
    let mut ok = py::eq(at(data, "request")?, at(packet, "request")?);
    if ok {
        for k in ["provider", "effort", "pins"] {
            if !py::eq(at(data, k)?, at(scope, k)?) {
                ok = false;
                break;
            }
        }
    }
    ok = ok
        && py::eq(at(data, "coverage")?, at(scope, "files")?)
        && at(data, "reference")?.as_str().is_some_and(reference_ok);
    require(ok, ERROR, "")?;
    let findings = at(data, "findings")?;
    let verdict = if py::truthy(findings) {
        "changes_requested"
    } else {
        "approved"
    };
    let ok =
        matches!(findings, Value::Array(f) if f.len() <= 64) && *at(data, "verdict")? == verdict;
    require(ok, ERROR, "")?;
    for f in findings.as_array().into_iter().flatten() {
        let ok = match f {
            Value::Object(m)
                if m.len() == 3
                    && ["path", "line", "summary"]
                        .iter()
                        .all(|k| m.contains_key(*k)) =>
            {
                let path_ok = match &m["path"] {
                    Value::String(p) => match at(scope, "files")? {
                        Value::Object(files) => files.contains_key(p),
                        Value::Array(items) => items.iter().any(|x| py::eq(x, &m["path"])),
                        Value::String(s) => s.contains(p.as_str()),
                        _ => return Err(Error::raised("TypeError")),
                    },
                    _ => false,
                };
                path_ok
                    // `type(line) is int and 0 < line < 2**31`: floats and bools are not ints.
                    && m["line"].as_i64().is_some_and(|l| 0 < l && l < 1 << 31)
                    && match &m["summary"] {
                        Value::String(s) => {
                            !text::strip(s).is_empty() && py::len(s) <= 1000 && isprintable(s)
                        }
                        _ => false,
                    }
            }
            _ => false,
        };
        require(ok, ERROR, "")?;
    }
    let text = canonical(data)?;
    require(
        !super::delivery_checks::SECRET.is_match(text.as_bytes()),
        ERROR,
        "",
    )
}
